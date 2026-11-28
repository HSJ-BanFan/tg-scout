#!/usr/bin/env python3
"""Interactive one-time Telegram login helper for standalone tg-scout setups.

Creates ~/.config/tg-scout/config.json and ~/.config/tg-scout/user_session.session
(or writes to TG_SCOUT_CONFIG / TG_SCOUT_SESSION if set).
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import sys
from pathlib import Path

from telethon import TelegramClient

from tg_scout.config import _parse_proxy_config, _parse_proxy_url, _standard_config_dir


def _resolve_target_paths() -> tuple[Path, Path]:
    cfg_env = os.environ.get("TG_SCOUT_CONFIG", "").strip()
    sess_env = os.environ.get("TG_SCOUT_SESSION", "").strip()
    base = _standard_config_dir()
    cfg_path = Path(cfg_env).expanduser() if cfg_env else base / "config.json"
    sess_path = Path(sess_env).expanduser() if sess_env else base / "user_session.session"
    return cfg_path, sess_path


def _prompt_config(cfg_path: Path) -> dict:
    if cfg_path.exists():
        use_existing = input(f"Found existing config at {cfg_path}. Reuse it? [Y/n]: ").strip().lower()
        if use_existing in ("", "y", "yes"):
            return json.loads(cfg_path.read_text(encoding="utf-8-sig"))

    raw_api_id = input("Telegram api_id (from https://my.telegram.org): ").strip()
    api_id = int(raw_api_id)
    if api_id <= 0:
        raise ValueError("api_id must be a positive integer")

    api_hash = getpass.getpass("Telegram api_hash (hidden): ").strip()
    if not api_hash:
        raise ValueError("api_hash must not be empty")

    proxy_raw = input("Optional proxy URL (e.g. socks5://127.0.0.1:7890, blank for direct): ").strip()
    payload: dict = {"api_id": api_id, "api_hash": api_hash}
    if proxy_raw:
        # Validate fail-closed before saving.
        _parse_proxy_url(proxy_raw)
        payload["proxy"] = proxy_raw
    else:
        payload["proxy_config"] = {
            "protocol": "socks5",
            "host": "",
            "port": 0,
            "username": "",
            "password": "",
        }

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    if sys.platform != "win32":
        os.chmod(cfg_path, 0o600)
    print(f"Saved config to {cfg_path}")
    return payload


def _extract_proxy(cfg: dict):
    if cfg.get("proxy_config") is not None:
        proxy_tuple, _ = _parse_proxy_config(cfg["proxy_config"])
        if proxy_tuple is not None:
            return proxy_tuple
    if cfg.get("proxy"):
        proxy_tuple, _ = _parse_proxy_url(cfg["proxy"])
        return proxy_tuple
    return None


async def _run_login(cfg: dict, session_path: Path) -> None:
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_stem = str(session_path.with_suffix("")) if session_path.suffix == ".session" else str(session_path)
    proxy = _extract_proxy(cfg)

    client = TelegramClient(session_stem, int(cfg["api_id"]), str(cfg["api_hash"]), proxy=proxy)
    await client.start()
    try:
        me = await client.get_me()
        print(f"Authorized as account id={me.id}. Session saved to {session_path}")
        if sys.platform != "win32" and session_path.exists():
            os.chmod(session_path, 0o600)
    finally:
        await client.disconnect()


def main() -> int:
    cfg_path, sess_path = _resolve_target_paths()
    try:
        cfg = _prompt_config(cfg_path)
        asyncio.run(_run_login(cfg, sess_path))
        return 0
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Login setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
