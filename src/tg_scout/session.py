"""Read-only Telethon session loading, file locking, and safe client lifecycle."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path

from telethon import TelegramClient
from telethon.crypto import AuthKey
from telethon.errors import AuthKeyDuplicatedError, FloodWaitError
from telethon.sessions import MemorySession

from tg_scout.config import AppPaths, load_config, resolve_paths

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover - non-Windows fallback
    import fcntl


class RateLimitError(RuntimeError):
    """Raised when Telegram returns FloodWaitError."""

    def __init__(self, retry_after: int, message: str | None = None) -> None:
        self.retry_after = int(retry_after)
        super().__init__(
            message or f"Telegram rate limit exceeded; retry after {self.retry_after}s"
        )


class SessionConflictError(RuntimeError):
    """Raised when an active AstrBot process conflicts on the same auth_key."""


def translate_telethon_error(exc: BaseException) -> BaseException:
    """Translate known Telethon rate-limit or auth-key conflict errors."""
    if isinstance(exc, FloodWaitError):
        return RateLimitError(getattr(exc, "seconds", 0))
    if isinstance(exc, AuthKeyDuplicatedError) or "wrong session id" in str(exc).lower():
        return SessionConflictError(
            "Telegram auth_key conflict (likely concurrent traffic from a running "
            "AstrBot process sharing the same session). Stop AstrBot or point "
            "TG_SCOUT_SESSION to a dedicated read-only session file."
        )
    return exc


@contextmanager
def account_lock(lock_path: Path, timeout_seconds: float = 30.0) -> Iterator[None]:
    """Acquire an exclusive non-blocking process lock with gentle polling."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")

        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            try:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - non-Windows fallback
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout_seconds:.1f}s waiting for account lock: {path}"
                    ) from exc
                time.sleep(min(0.1, remaining))

        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover - non-Windows fallback
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def load_readonly_memory_session(session_path: Path) -> MemorySession:
    """Open a Telethon SQLite .session file with ?mode=ro and load into MemorySession."""
    path = Path(session_path)
    if not path.exists():
        raise FileNotFoundError(f"Session file not found: {path}")

    uri = f"{path.resolve().as_uri()}?mode=ro"
    entity_rows: list[tuple[int, int, str | None, str | None, str | None]] = []
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
            row = conn.execute(
                "SELECT dc_id, server_address, port, auth_key FROM sessions LIMIT 1"
            ).fetchone()
            has_entities = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                ).fetchone()
                is not None
            )
            if has_entities:
                for eid, ehash, username, phone, name in conn.execute(
                    "SELECT id, hash, username, phone, name FROM entities"
                ):
                    if eid is None or ehash is None:
                        continue
                    norm_username = (
                        username.lower() if isinstance(username, str) and username else None
                    )
                    norm_phone = str(phone) if phone is not None else None
                    entity_rows.append(
                        (int(eid), int(ehash), norm_username, norm_phone, name)
                    )
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to read SQLite session {path}: {exc}") from exc

    if not row or len(row) < 4 or not row[3]:
        raise RuntimeError("No authorized local session is available")

    dc_id, server_address, port, auth_key = row[0], row[1], row[2], row[3]
    session = MemorySession()
    session.set_dc(int(dc_id), str(server_address), int(port))
    session.auth_key = AuthKey(data=bytes(auth_key))
    if entity_rows:
        session._entities.update(
            session._entity_values_to_row(*item) for item in entity_rows
        )
    return session


@asynccontextmanager
async def open_client(paths: AppPaths | None = None) -> AsyncIterator[TelegramClient]:
    """Acquire account lock, connect read-only MemorySession client, and yield it.

    Proxy routing is driven strictly by ``cfg.proxy`` (explicitly parsed from the
    config file). Telethon's ``TelegramClient`` does not read ambient
    ``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``ALL_PROXY`` environment variables.
    """
    resolved = paths or resolve_paths()
    with account_lock(resolved.lock_path):
        cfg = load_config(resolved.config_path)
        session = load_readonly_memory_session(resolved.session_path)
        # Explicit proxy=cfg.proxy ensures ambient shell proxy env vars are ignored.
        client = TelegramClient(
            session,
            cfg.api_id,
            cfg.api_hash,
            proxy=cfg.proxy,
            receive_updates=False,
            connection_retries=1,
            request_retries=0,
            flood_sleep_threshold=0,
            timeout=15,
        )
        try:
            try:
                await asyncio.wait_for(client.connect(), timeout=20.0)
                authorized = await asyncio.wait_for(
                    client.is_user_authorized(), timeout=15.0
                )
            except BaseException as exc:
                translated = translate_telethon_error(exc)
                if translated is not exc:
                    raise translated from exc
                raise

            if not authorized:
                raise RuntimeError("Telegram session is not authorized")

            yield client
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
