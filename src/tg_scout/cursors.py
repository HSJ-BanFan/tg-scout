"""Atomic JSON store for per-agent named incremental message cursors."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _local_tz():
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:  # pragma: no cover - Windows tzdata fallback
        return timezone(timedelta(hours=8))


class CursorStore:
    """Persistent JSON cursor store keyed by (cursor_name, chat_id)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not self.path.exists():
            return {}
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Cursor file must contain a JSON object: {self.path}")
        return data

    def _save(self, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)

    def get(self, cursor_name: str, chat_id: int | str) -> dict[str, Any] | None:
        """Return cursor entry for (cursor_name, chat_id), or None if unset."""
        data = self._load()
        bucket = data.get(cursor_name)
        if not isinstance(bucket, dict):
            return None
        entry = bucket.get(str(chat_id))
        return dict(entry) if isinstance(entry, dict) else None

    def set(
        self,
        cursor_name: str,
        chat_id: int | str,
        last_message_id: int,
        last_message_date: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist the latest read message ID for (cursor_name, chat_id)."""
        name = str(cursor_name).strip()
        if not name:
            raise ValueError("cursor_name must not be empty")
        data = self._load()
        bucket = data.get(name)
        if not isinstance(bucket, dict):
            bucket = {}
            data[name] = bucket

        entry = {
            "last_message_id": int(last_message_id),
            "last_message_date": last_message_date,
            "updated_at": datetime.now(_local_tz()).isoformat(),
        }
        bucket[str(chat_id)] = entry
        self._save(data)
        return dict(entry)

    def list_all(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return all persisted cursors."""
        return self._load()

    def reset(self, cursor_name: str, chat_id: int | str | None = None) -> int:
        """Remove a specific chat cursor or an entire named cursor. Returns removed count."""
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
