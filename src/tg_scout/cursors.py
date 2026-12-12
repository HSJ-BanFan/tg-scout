"""Atomic JSON store for per-agent named incremental message cursors."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tg_scout.session import account_lock


def _locked(method: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize read-modify-write operations across local cursor writers."""
    @wraps(method)
    def wrapped(self: CursorStore, *args: Any, **kwargs: Any) -> Any:
        with account_lock(self.path.with_suffix(self.path.suffix + ".lock")):
            return method(self, *args, **kwargs)

    return wrapped


def _local_tz():
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:  # pragma: no cover - Windows tzdata fallback
        return timezone(timedelta(hours=8))


class CursorStore:
    """Persistent JSON cursor store keyed by (cursor_name, chat_id) with pending staging."""

    def __init__(self, path: Path, pending_path: Path | None = None) -> None:
        self.path = Path(path)
        self.pending_path = (
            Path(pending_path)
            if pending_path is not None
            else self.path.with_name(f"{self.path.stem}_pending{self.path.suffix}")
        )

    @staticmethod
    def _load_file(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
        if not path.exists():
            return {}
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Cursor file must contain a JSON object: {path}")
        return data

    @staticmethod
    def _save_file(path: Path, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)

    def _load(self) -> dict[str, dict[str, dict[str, Any]]]:
        return self._load_file(self.path)

    def _save(self, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        self._save_file(self.path, data)

    def _load_pending(self) -> dict[str, dict[str, dict[str, Any]]]:
        return self._load_file(self.pending_path)

    def _save_pending(self, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        self._save_file(self.pending_path, data)

    @staticmethod
    def _normalize_name(cursor_name: str) -> str:
        name = str(cursor_name).strip()
        if not name:
            raise ValueError("cursor_name must not be empty")
        return name

    def get(self, cursor_name: str, chat_id: int | str) -> dict[str, Any] | None:
        """Return committed cursor entry for (cursor_name, chat_id), or None if unset."""
        data = self._load()
        bucket = data.get(cursor_name)
        if not isinstance(bucket, dict):
            return None
        entry = bucket.get(str(chat_id))
        return dict(entry) if isinstance(entry, dict) else None

    def get_pending(self, cursor_name: str, chat_id: int | str) -> dict[str, Any] | None:
        """Return staged pending entry for (cursor_name, chat_id), or None if unset."""
        data = self._load_pending()
        bucket = data.get(cursor_name)
        if not isinstance(bucket, dict):
            return None
        entry = bucket.get(str(chat_id))
        return dict(entry) if isinstance(entry, dict) else None

    @_locked
    def set(
        self,
        cursor_name: str,
        chat_id: int | str,
        last_message_id: int,
        last_message_date: str | None = None,
    ) -> dict[str, Any]:
        """Atomically advance a committed message ID without regressing its metadata."""
        name = self._normalize_name(cursor_name)
        msg_id = int(last_message_id)
        data = self._load()
        bucket = data.get(name)
        if not isinstance(bucket, dict):
            bucket = {}
            data[name] = bucket

        key = str(chat_id)
        existing = bucket.get(key)
        if isinstance(existing, dict) and int(existing.get("last_message_id", 0)) >= msg_id:
            entry = existing
            msg_id = int(existing["last_message_id"])
        else:
            entry = {
                "last_message_id": msg_id,
                "last_message_date": last_message_date,
                "updated_at": datetime.now(_local_tz()).isoformat(),
            }
            bucket[key] = entry
            self._save(data)

        # Drop any pending watermark already superseded by this direct commit.
        pending = self._load_pending()
        p_bucket = pending.get(name)
        if isinstance(p_bucket, dict) and key in p_bucket:
            p_entry = p_bucket.get(key)
            if not isinstance(p_entry, dict) or int(p_entry.get("last_message_id", 0)) <= msg_id:
                del p_bucket[key]
                if not p_bucket:
                    del pending[name]
                self._save_pending(pending)

        return dict(entry)

    @_locked
    def stage(
        self,
        cursor_name: str,
        chat_id: int | str,
        last_message_id: int,
        last_message_date: str | None = None,
    ) -> dict[str, Any] | None:
        """Record a monotonic pending watermark without mutating committed cursors.

        Returns the staged entry if greater than the committed cursor, or None if
        the message ID is already committed.
        """
        name = self._normalize_name(cursor_name)
        msg_id = int(last_message_id)
        key = str(chat_id)

        committed = self.get(name, key)
        if committed is not None and int(committed.get("last_message_id", 0)) >= msg_id:
            return None

        pending = self._load_pending()
        bucket = pending.get(name)
        if not isinstance(bucket, dict):
            bucket = {}
            pending[name] = bucket

        existing = bucket.get(key)
        if isinstance(existing, dict) and int(existing.get("last_message_id", 0)) >= msg_id:
            return dict(existing)

        entry = {
            "last_message_id": msg_id,
            "last_message_date": last_message_date,
            "staged_at": datetime.now(_local_tz()).isoformat(),
        }
        bucket[key] = entry
        self._save_pending(pending)
        return dict(entry)

    def list_all(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return all persisted committed cursors."""
        return self._load()

    def list_pending(self, cursor_name: str | None = None) -> dict[str, dict[str, dict[str, Any]]]:
        """Return staged pending watermarks (all cursors, or a single named cursor)."""
        pending = self._load_pending()
        if cursor_name is None:
            return pending
        bucket = pending.get(cursor_name)
        if isinstance(bucket, dict) and bucket:
            return {cursor_name: dict(bucket)}
        return {}

    @_locked
    def commit_pending(
        self,
        cursor_name: str,
        chat_id: int | str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Atomically promote staged pending watermarks to committed cursors.

        Only advances cursors monotonically; stale pending entries are cleared
        without rolling back newer committed IDs. Returns newly committed entries.
        All selected chats advance in one committed-file replacement. Pending
        cleanup is a separate replacement; retry safely if cleanup fails.
        """
        name = self._normalize_name(cursor_name)
        pending = self._load_pending()
        p_bucket = pending.get(name)
        if not isinstance(p_bucket, dict) or not p_bucket:
            return {}

        target_keys = [str(chat_id)] if chat_id is not None else list(p_bucket.keys())
        matched_keys = [k for k in target_keys if k in p_bucket]
        if not matched_keys:
            return {}

        committed = self._load()
        c_bucket = committed.get(name)
        if not isinstance(c_bucket, dict):
            c_bucket = {}

        now_iso = datetime.now(_local_tz()).isoformat()
        updated_entries: dict[str, dict[str, Any]] = {}

        for key in matched_keys:
            p_entry = p_bucket.get(key)
            if not isinstance(p_entry, dict):
                continue
            p_id = int(p_entry["last_message_id"])
            existing = c_bucket.get(key)
            if isinstance(existing, dict) and int(existing.get("last_message_id", 0)) >= p_id:
                continue
            new_entry = {
                "last_message_id": p_id,
                "last_message_date": p_entry.get("last_message_date"),
                "updated_at": now_iso,
            }
            c_bucket[key] = new_entry
            updated_entries[key] = dict(new_entry)

        if updated_entries:
            committed[name] = c_bucket
            self._save(committed)

        for key in matched_keys:
            p_bucket.pop(key, None)
        if not p_bucket:
            pending.pop(name, None)
        self._save_pending(pending)

        return updated_entries

    @_locked
    def discard_pending(self, cursor_name: str, chat_id: int | str | None = None) -> int:
        """Discard staged pending entries for one chat or an entire named cursor."""
        return self._discard_pending(cursor_name, chat_id)

    def _discard_pending(self, cursor_name: str, chat_id: int | str | None = None) -> int:
        pending = self._load_pending()
        bucket = pending.get(cursor_name)
        if not isinstance(bucket, dict):
            return 0

        if chat_id is None:
            removed = len(bucket)
            del pending[cursor_name]
            self._save_pending(pending)
            return removed

        key = str(chat_id)
        if key not in bucket:
            return 0
        del bucket[key]
        if not bucket:
            del pending[cursor_name]
        self._save_pending(pending)
        return 1

    @_locked
    def reset(
        self,
        cursor_name: str,
        chat_id: int | str | None = None,
        *,
        pending_only: bool = False,
    ) -> int:
        """Remove a specific chat cursor or an entire named cursor. Returns removed count."""
        if pending_only:
            return self._discard_pending(cursor_name, chat_id=chat_id)

        self._discard_pending(cursor_name, chat_id=chat_id)

        data = self._load()
        bucket = data.get(cursor_name)
        if not isinstance(bucket, dict):
            return 0

        if chat_id is None:
            removed = len(bucket)
            del data[cursor_name]
            self._save(data)
            return removed

        key = str(chat_id)
        if key not in bucket:
            return 0
        del bucket[key]
        if not bucket:
            del data[cursor_name]
        self._save(data)
        return 1
