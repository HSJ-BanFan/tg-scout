"""Strict privacy guardrails blocking private DMs and bot chats."""

from __future__ import annotations

import re
from typing import Any

from telethon import types

ALLOWED_KINDS: set[str] = {"channel", "group"}
_NUMERIC_ID_RE = re.compile(r"^[+-]?\d+$")


def classify_entity(entity: Any, dialog: Any = None) -> str:
    """Classify a Telethon entity/dialog into 'channel', 'group', 'bot', or 'private'."""
    if entity is None:
        if dialog is not None:
            if getattr(dialog, "is_group", False):
                return "group"
            if getattr(dialog, "is_channel", False):
                return "channel"
        return "private"

    if bool(getattr(entity, "broadcast", False)):
        return "channel"

    if bool(getattr(entity, "megagroup", False)) or bool(
        getattr(entity, "gigagroup", False)
    ):
        return "group"

    if bool(getattr(entity, "bot", False)):
        return "bot"

    if dialog is not None and bool(getattr(dialog, "is_group", False)):
        return "group"

    if bool(getattr(entity, "is_group", False)):
        return "group"

    if isinstance(entity, (types.Chat, types.ChatForbidden)) or type(entity).__name__ in {
        "Chat",
        "ChatForbidden",
    }:
        return "group"

    if isinstance(entity, (types.Channel, types.ChannelForbidden)):
        return "channel"

    if dialog is not None and bool(getattr(dialog, "is_channel", False)):
        return "channel"

    return "private"


def is_allowed_kind(kind: str) -> bool:
    """Return True only for allowed broadcast channels and groups."""
    return kind in ALLOWED_KINDS


def assert_allowed_entity(entity: Any, dialog: Any = None) -> str:
    """Verify an entity is an allowed channel or group, or raise PermissionError."""
    kind = classify_entity(entity, dialog=dialog)
    if not is_allowed_kind(kind):
        raise PermissionError(
            f"Access denied: '{kind}' chats are blocked (only channels and groups are allowed)"
        )
    return kind


def _normalize_username(value: str | None) -> str:
    if not value:
        return ""
    return str(value).strip().lstrip("@").casefold()


def _dialog_usernames(dialog: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    primary = _normalize_username(dialog.get("username"))
    if primary:
        names.add(primary)
    for item in dialog.get("usernames") or ():
        if isinstance(item, str):
            norm = _normalize_username(item)
        else:
            if getattr(item, "active", True) is False:
                continue
            norm = _normalize_username(getattr(item, "username", None))
        if norm:
            names.add(norm)
    return names


def _format_candidates(candidates: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in candidates[:10]:
        chat_id = item.get("id")
        kind = item.get("kind", "unknown")
        title = item.get("title") or "<untitled>"
        username = item.get("username")
        uname_suffix = f" (@{username})" if username else ""
        parts.append(f"[{kind}] {title}{uname_suffix} (id={chat_id})")
    if len(candidates) > 10:
        parts.append(f"... and {len(candidates) - 10} more")
    return "; ".join(parts)


def _match_numeric_id(dialogs: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    try:
        numeric_value = int(query)
    except ValueError:
        return []
    matches: list[dict[str, Any]] = []
    for dialog in dialogs:
        for key in ("id", "entity_id"):
            val = dialog.get(key)
            if val is None or isinstance(val, bool):
                continue
            try:
                if int(val) == numeric_value:
                    matches.append(dialog)
                    break
            except (TypeError, ValueError):
                if str(val).strip() == query:
                    matches.append(dialog)
                    break
    return matches


def resolve_allowed_chat(dialogs: list[dict[str, Any]], target: str) -> dict[str, Any]:
    """Resolve a target reference strictly against allowed channel/group dialogs."""
    query = str(target).strip()
    if not query:
        raise ValueError("Chat target must not be empty")

    allowed = [d for d in dialogs if is_allowed_kind(str(d.get("kind") or ""))]
    blocked = [d for d in dialogs if not is_allowed_kind(str(d.get("kind") or ""))]

    def _pick_tier(
        allowed_matches: list[dict[str, Any]],
        blocked_matches: list[dict[str, Any]],
        tier_label: str,
    ) -> dict[str, Any] | None:
        if len(allowed_matches) == 1:
            return allowed_matches[0]
        if len(allowed_matches) > 1:
            raise ValueError(
                f"Ambiguous chat target {target!r} ({tier_label}): "
                f"{_format_candidates(allowed_matches)}"
            )
        if blocked_matches:
            raise PermissionError(
                f"Access denied: target {target!r} resolves only to blocked private/bot chat(s)"
            )
        return None

    # 1. Exact numeric id / entity_id
    if _NUMERIC_ID_RE.match(query):
        picked = _pick_tier(
            _match_numeric_id(allowed, query),
            _match_numeric_id(blocked, query),
            "numeric id",
        )
        if picked is not None:
            return picked

    # 2. Exact @username / username / collectible usernames (case-insensitive)
    uname_query = _normalize_username(query)
    if uname_query:
        picked = _pick_tier(
            [d for d in allowed if uname_query in _dialog_usernames(d)],
            [d for d in blocked if uname_query in _dialog_usernames(d)],
            "username",
        )
        if picked is not None:
            return picked

    # 3. Exact title (case-insensitive)
    title_query = query.casefold()
    picked = _pick_tier(
        [d for d in allowed if str(d.get("title") or "").strip().casefold() == title_query],
        [d for d in blocked if str(d.get("title") or "").strip().casefold() == title_query],
        "exact title",
    )
    if picked is not None:
        return picked

    # 4. Substring title match (case-insensitive)
    picked = _pick_tier(
        [d for d in allowed if title_query in str(d.get("title") or "").casefold()],
        [d for d in blocked if title_query in str(d.get("title") or "").casefold()],
        "title substring",
    )
    if picked is not None:
        return picked

    raise LookupError(f"Allowed channel or group not found for target: {target!r}")
