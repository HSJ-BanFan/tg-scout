"""Strictly read-only Telethon operations for Telegram channels, groups, folders, and threads."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, NoReturn

from telethon import errors, functions, utils
from telethon.tl import types

from tg_scout.config import AppPaths, load_config, resolve_paths
from tg_scout.cursors import CursorStore
from tg_scout.extract import (
    apply_budget,
    dedup_digest_chats,
    extract_links,
    extract_media_summary,
    is_service_message,
    merge_grouped_messages,
    normalize_message,
    parse_since,
    serialized_len,
    to_shanghai_iso,
)
from tg_scout.guard import (
    ALLOWED_KINDS,
    assert_allowed_entity,
    classify_entity,
    is_allowed_kind,
    resolve_allowed_chat,
)
from tg_scout.rules import RulesStore, detect_noise_flags, is_chat_blocked
from tg_scout.session import RateLimitError, open_client, translate_telethon_error

_MAX_LIMIT = 200
_DIGEST_SLEEP_SECONDS = 0.3
_DIALOG_CACHE_TTL_SECONDS = 60.0
_DIALOG_CACHE_FILENAME = "dialogs_cache.json"
_WIN_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _rethrow_telethon_error(exc: BaseException) -> NoReturn:
    """Translate FloodWaitError / AuthKeyDuplicatedError / wrong session ID cleanly."""
    translated = translate_telethon_error(exc)
    if translated is not exc:
        raise translated from exc
    if isinstance(exc, errors.FloodWaitError):
        seconds = int(getattr(exc, "seconds", 0) or 0)
        raise RateLimitError(seconds) from exc
    raise exc


def _load_rules_dict(paths: AppPaths, ignore_rules: bool = False) -> dict[str, Any] | None:
    """Load persistent filtering rules unless ignore_rules=True."""
    if ignore_rules:
        return None
    rules_path = getattr(paths, "rules_path", None) or (Path(paths.state_dir) / "rules.json")
    return RulesStore(rules_path).load()


def _title_text(value: Any) -> str:
    """Extract string title from TextWithEntities or plain string."""
    if value is None:
        return ""
    text = getattr(value, "text", None)
    return str(text if text is not None else value)


def _json_app_config_value(value: Any) -> Any:
    """Recursively unwrap Telethon JSONValue TL objects."""
    if hasattr(value, "value"):
        return _json_app_config_value(value.value)
    if hasattr(value, "data"):
        return _json_app_config_value(value.data)
    if isinstance(value, list):
        return [_json_app_config_value(item) for item in value]
    if hasattr(value, "key"):
        return {value.key: _json_app_config_value(value.value)}
    return value


def _clamp_limit(limit: int, default: int = 50) -> int:
    if limit is None:
        return default
    if limit <= 0:
        raise ValueError("limit must be a positive integer")
    return min(int(limit), _MAX_LIMIT)


def _peer_ids(peers: list[Any] | None) -> set[int]:
    ids: set[int] = set()
    for peer in peers or []:
        try:
            ids.add(utils.get_peer_id(peer))
        except Exception:
            continue
    return ids


def _is_dialog_muted(dialog: Any) -> bool:
    raw_dialog = getattr(dialog, "dialog", None)
    notify = getattr(raw_dialog, "notify_settings", None) if raw_dialog is not None else None
    mute_until = getattr(notify, "mute_until", None) if notify is not None else None
    if mute_until is None:
        return False
    if isinstance(mute_until, int):
        return mute_until > 0
    return True


def _dialog_matches_filter(dialog: Any, dlg_filter: Any, kind: str) -> bool:
    """Evaluate Telegram DialogFilter / DialogFilterChatlist / DialogFilterDefault rules."""
    if isinstance(dlg_filter, types.DialogFilterDefault) or type(dlg_filter).__name__ == "DialogFilterDefault":
        return True

    peer_id = int(getattr(dialog, "id"))
    include_ids = _peer_ids(getattr(dlg_filter, "include_peers", None))
    pinned_ids = _peer_ids(getattr(dlg_filter, "pinned_peers", None))
    explicit_ids = include_ids | pinned_ids

    if isinstance(dlg_filter, types.DialogFilterChatlist) or type(dlg_filter).__name__ == "DialogFilterChatlist":
        return peer_id in explicit_ids

    exclude_ids = _peer_ids(getattr(dlg_filter, "exclude_peers", None))
    if peer_id in exclude_ids:
        return False
    if peer_id in explicit_ids:
        return True

    if getattr(dlg_filter, "exclude_archived", False) and bool(getattr(dialog, "archived", False)):
        return False
    if getattr(dlg_filter, "exclude_muted", False) and _is_dialog_muted(dialog):
        return False
    if getattr(dlg_filter, "exclude_read", False):
        unread = int(getattr(dialog, "unread_count", 0) or 0)
        raw_dialog = getattr(dialog, "dialog", None)
        unread_mark = bool(getattr(raw_dialog, "unread_mark", False)) if raw_dialog else False
        if unread == 0 and not unread_mark:
            return False

    if kind == "channel" and getattr(dlg_filter, "broadcasts", False):
        return True
    if kind == "group" and getattr(dlg_filter, "groups", False):
        return True
    if kind == "bot" and getattr(dlg_filter, "bots", False):
        return True
    if kind == "private" and (getattr(dlg_filter, "contacts", False) or getattr(dlg_filter, "non_contacts", False)):
        return True
    return False


def _dialog_to_record(dialog: Any, kind: str, folder_names: list[str] | None = None) -> dict[str, Any]:
    """Convert an allowed Telethon Dialog into a metadata dictionary for guard/CLI."""
    entity = dialog.entity
    usernames = [
        item.username
        for item in (getattr(entity, "usernames", None) or [])
        if getattr(item, "active", False) and getattr(item, "username", None)
    ]
    return {
        "id": int(dialog.id),
        "entity_id": int(getattr(entity, "id", dialog.id)),
        "title": str(getattr(dialog, "title", None) or getattr(entity, "title", "") or ""),
        "username": getattr(entity, "username", None),
        "usernames": usernames,
        "kind": kind,
        "is_forum": bool(getattr(entity, "forum", False)),
        "archived": bool(getattr(dialog, "archived", False)),
        "unread_count": int(getattr(dialog, "unread_count", 0) or 0),
        "pinned": bool(getattr(dialog, "pinned", False)),
        "folder_names": list(folder_names or []),
        "entity": entity,
        "input_entity": getattr(dialog, "input_entity", None),
        "dialog": dialog,
    }


def _public_chat_meta(record: dict[str, Any], *, blocked_by_rule: bool | None = None) -> dict[str, Any]:
    """Strip internal Telethon objects before returning/serializing chat metadata."""
    meta = {
        "id": record["id"],
        "entity_id": record["entity_id"],
        "title": record["title"],
        "username": record["username"],
        "kind": record["kind"],
        "is_forum": record["is_forum"],
        "archived": record["archived"],
        "unread_count": record["unread_count"],
        "folder_names": record.get("folder_names", []),
    }
    if blocked_by_rule is not None:
        meta["blocked_by_rule"] = bool(blocked_by_rule)
    return meta


def _channel_entity_id_for_url(chat_id: int, entity_id: int | None) -> int | None:
    """Return entity_id only when chat_id represents a channel/supergroup (-100...)."""
    if str(int(chat_id)).startswith("-100") and entity_id is not None:
        return int(entity_id)
    return None


def _cache_safe_record(record: dict[str, Any]) -> dict[str, Any]:
    """Extract only safe non-secret fields for local dialog metadata cache."""
    return {
        "id": int(record["id"]),
        "entity_id": int(record["entity_id"]),
        "title": str(record.get("title") or ""),
        "username": record.get("username"),
        "usernames": list(record.get("usernames") or []),
        "kind": str(record["kind"]),
        "is_forum": bool(record.get("is_forum", False)),
        "archived": bool(record.get("archived", False)),
    }


def _session_cache_key(paths: AppPaths) -> tuple[str, int | None, int | None]:
    """Return cache key (resolved session_path, mtime_ns, size)."""
    session_path = Path(paths.session_path)
    resolved_str = str(session_path.resolve())
    if not session_path.exists():
        return resolved_str, None, None
    stat = session_path.stat()
    return resolved_str, stat.st_mtime_ns, stat.st_size


def _read_dialogs_cache(
    paths: AppPaths,
    ttl_seconds: float = _DIALOG_CACHE_TTL_SECONDS,
) -> list[dict[str, Any]] | None:
    """Load cached allowed dialog metadata if present, fresh, and matching session key."""
    cache_path = Path(paths.state_dir) / _DIALOG_CACHE_FILENAME
    if not cache_path.exists():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None

    cached_at = payload.get("cached_at")
    if not isinstance(cached_at, (int, float)) or (time.time() - float(cached_at)) > ttl_seconds:
        return None

    sess_key, mtime_ns, size = _session_cache_key(paths)
    if (
        payload.get("session_path") != sess_key
        or payload.get("session_mtime_ns") != mtime_ns
        or payload.get("session_size") != size
    ):
        return None

    dialogs = payload.get("dialogs")
    if not isinstance(dialogs, list):
        return None
    return [d for d in dialogs if isinstance(d, dict) and is_allowed_kind(str(d.get("kind") or ""))]


def _write_dialogs_cache(paths: AppPaths, dialog_records: list[dict[str, Any]]) -> None:
    """Atomically cache safe non-secret metadata for allowed channels and groups."""
    cache_path = Path(paths.state_dir) / _DIALOG_CACHE_FILENAME
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        sess_key, mtime_ns, size = _session_cache_key(paths)
        safe_dialogs = [
            _cache_safe_record(r)
            for r in dialog_records
            if is_allowed_kind(str(r.get("kind") or ""))
        ]
        payload = {
            "version": 1,
            "session_path": sess_key,
            "session_mtime_ns": mtime_ns,
            "session_size": size,
            "cached_at": time.time(),
            "dialogs": safe_dialogs,
        }
        tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except Exception:
        pass


async def _iter_classified_dialogs(client: Any) -> tuple[list[tuple[Any, str]], dict[str, int]]:
    """Scan client.iter_dialogs once and classify every dialog through guard.py."""
    raw_dialogs: list[tuple[Any, str]] = []
    counts: dict[str, int] = {"channel": 0, "group": 0, "blocked_private": 0, "blocked_bot": 0}
    try:
        async for dialog in client.iter_dialogs(limit=None):
            kind = classify_entity(dialog.entity, dialog)
            if kind in ALLOWED_KINDS:
                counts[kind] += 1
            elif kind == "bot":
                counts["blocked_bot"] += 1
            else:
                counts["blocked_private"] += 1
            raw_dialogs.append((dialog, kind))
    except Exception as exc:
        _rethrow_telethon_error(exc)
    return raw_dialogs, counts


async def _collect_dialogs(
    client: Any,
    paths: AppPaths | None = None,
) -> list[dict[str, Any]]:
    """Fetch and classify all dialogs without calling GetDialogFiltersRequest."""
    raw_dialogs, _ = await _iter_classified_dialogs(client)
    records = [_dialog_to_record(dialog, kind) for dialog, kind in raw_dialogs]
    if paths is not None:
        _write_dialogs_cache(paths, records)
    return records


async def _collect_dialogs_and_folders(
    client: Any,
    paths: AppPaths | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Fetch all dialogs and folders once, gating strictly through guard.py."""
    try:
        filters_resp = await client(functions.messages.GetDialogFiltersRequest())
    except Exception as exc:
        _rethrow_telethon_error(exc)

    raw_filters = getattr(filters_resp, "filters", filters_resp) or []
    raw_dialogs, counts = await _iter_classified_dialogs(client)

    folder_records: list[dict[str, Any]] = []
    chat_folders_map: dict[int, list[str]] = {}

    for f in raw_filters:
        is_default = isinstance(f, types.DialogFilterDefault) or type(f).__name__ == "DialogFilterDefault"
        folder_id = 0 if is_default else int(getattr(f, "id", 0))
        folder_title = "All Chats" if is_default else _title_text(getattr(f, "title", ""))

        allowed_ids: list[int] = []
        channel_count = 0
        group_count = 0
        for dialog, kind in raw_dialogs:
            if not is_allowed_kind(kind):
                continue
            if _dialog_matches_filter(dialog, f, kind):
                did = int(dialog.id)
                allowed_ids.append(did)
                if kind == "channel":
                    channel_count += 1
                elif kind == "group":
                    group_count += 1
                if not is_default and folder_title:
                    chat_folders_map.setdefault(did, []).append(folder_title)

        folder_records.append(
            {
                "id": folder_id,
                "title": folder_title,
                "is_default": is_default,
                "allowed_chat_count": len(allowed_ids),
                "channel_count": channel_count,
                "group_count": group_count,
                "chat_ids": allowed_ids,
            }
        )

    all_dialog_records: list[dict[str, Any]] = []
    for dialog, kind in raw_dialogs:
        did = int(dialog.id)
        all_dialog_records.append(_dialog_to_record(dialog, kind, chat_folders_map.get(did, [])))

    if paths is not None:
        _write_dialogs_cache(paths, all_dialog_records)

    return all_dialog_records, folder_records, counts


def _resolve_folder(folder_records: list[dict[str, Any]], folder_name: str) -> dict[str, Any]:
    """Match a folder by exact case-insensitive title or unique substring."""
    target = folder_name.strip().lower()
    if not target:
        raise ValueError("Folder name must not be empty")
    exact = [f for f in folder_records if f["title"].strip().lower() == target]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(f"Ambiguous folder name {folder_name!r}")
    partial = [f for f in folder_records if target in f["title"].strip().lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(f["title"] for f in partial)
        raise ValueError(f"Ambiguous folder name {folder_name!r}; candidates: {names}")
    raise LookupError(f"Folder {folder_name!r} not found")


def _resolve_target_chat(all_dialogs: list[dict[str, Any]], target: str) -> dict[str, Any]:
    """Resolve a target chat strictly via guard.resolve_allowed_chat and assert_allowed_entity."""
    matched = resolve_allowed_chat(all_dialogs, target)
    assert_allowed_entity(matched["entity"], matched.get("dialog"))
    return matched


async def _resolve_single_chat(
    client: Any,
    paths: AppPaths,
    target: str,
) -> dict[str, Any]:
    """Resolve a single allowed chat using short-TTL cache + get_input_entity, falling back to iter_dialogs."""
    cached = _read_dialogs_cache(paths)
    if cached and hasattr(client, "get_input_entity") and hasattr(client, "get_entity"):
        try:
            matched_cached = resolve_allowed_chat(cached, target)
        except LookupError:
            matched_cached = None
        if matched_cached is not None:
            try:
                input_entity = await client.get_input_entity(int(matched_cached["id"]))
                entity = await client.get_entity(input_entity)
            except Exception as exc:
                translated = translate_telethon_error(exc)
                if translated is not exc:
                    raise translated from exc
                if isinstance(exc, errors.FloodWaitError):
                    _rethrow_telethon_error(exc)
                entity = None
                input_entity = None
            if entity is not None:
                kind = assert_allowed_entity(entity)
                return {
                    "id": int(matched_cached["id"]),
                    "entity_id": int(getattr(entity, "id", matched_cached["entity_id"])),
                    "title": str(getattr(entity, "title", None) or matched_cached.get("title") or ""),
                    "username": getattr(entity, "username", matched_cached.get("username")),
                    "usernames": list(matched_cached.get("usernames") or []),
                    "kind": kind,
                    "is_forum": bool(getattr(entity, "forum", matched_cached.get("is_forum", False))),
                    "archived": bool(matched_cached.get("archived", False)),
                    "unread_count": 0,
                    "pinned": False,
                    "folder_names": [],
                    "entity": entity,
                    "input_entity": input_entity,
                    "dialog": None,
                }

    all_dialogs = await _collect_dialogs(client, paths=paths)
    return _resolve_target_chat(all_dialogs, target)


async def fetch_status(paths: AppPaths | None = None) -> dict[str, Any]:
    """Verify config, session authorization, quotas, and allowed dialog counts."""
    resolved = paths or resolve_paths()
    cfg = load_config(resolved.config_path)

    async with open_client(resolved) as client:
        try:
            me = await client.get_me()
        except Exception as exc:
            _rethrow_telethon_error(exc)

        quotas: dict[str, Any] = {}
        try:
            raw_cfg = await client(functions.help.GetAppConfigRequest(hash=0))
            cfg_map: dict[str, Any] = {}
            for item in getattr(getattr(raw_cfg, "config", None), "value", []) or []:
                cfg_map[item.key] = _json_app_config_value(item.value)
            tier = "premium" if bool(getattr(me, "premium", False)) else "default"
            quotas = {
                "premium": bool(getattr(me, "premium", False)),
                "folder_limit": cfg_map.get(f"dialog_filters_limit_{tier}"),
                "chats_per_folder": cfg_map.get(f"dialog_filters_chats_limit_{tier}"),
                "channel_supergroup_limit": cfg_map.get(f"channels_limit_{tier}"),
            }
        except Exception as exc:
            translated = translate_telethon_error(exc)
            if translated is not exc:
                raise translated from exc
            if isinstance(exc, errors.FloodWaitError):
                _rethrow_telethon_error(exc)
            quotas = {"premium": bool(getattr(me, "premium", False))}

        _, folder_records, counts = await _collect_dialogs_and_folders(client, paths=resolved)

    return {
        "kind": "status",
        "authorized": True,
        "proxy": cfg.proxy_redacted,
        "account": {
            "id": int(me.id),
            "premium": bool(getattr(me, "premium", False)),
        },
        "quotas": quotas,
        "dialogs": counts,
        "folder_count": sum(1 for f in folder_records if not f["is_default"]),
    }


async def list_folders(
    paths: AppPaths | None = None,
    include_empty: bool = False,
) -> dict[str, Any]:
    """List Telegram folders with allowed channel/group counts only."""
    resolved = paths or resolve_paths()
    async with open_client(resolved) as client:
        _, folder_records, _ = await _collect_dialogs_and_folders(client, paths=resolved)

    visible = []
    for f in folder_records:
        if f["is_default"]:
            continue
        if not include_empty and f["allowed_chat_count"] == 0:
            continue
        visible.append(
            {
                "id": f["id"],
                "title": f["title"],
                "allowed_chat_count": f["allowed_chat_count"],
                "channel_count": f["channel_count"],
                "group_count": f["group_count"],
            }
        )

    return {
        "kind": "folders",
        "count": len(visible),
        "folders": visible,
    }


async def list_chats(
    paths: AppPaths | None = None,
    folder: str | None = None,
    kind: str | None = None,
    query: str | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    """List allowed joined channels and groups, optionally filtered."""
    if kind is not None and kind not in ALLOWED_KINDS:
        raise ValueError(f"Unsupported kind {kind!r}; expected 'channel' or 'group'")

    resolved = paths or resolve_paths()
    rules = _load_rules_dict(resolved, ignore_rules=False) or {}

    async with open_client(resolved) as client:
        all_dialogs, folder_records, _ = await _collect_dialogs_and_folders(client, paths=resolved)

    folder_chat_ids: set[int] | None = None
    if folder is not None:
        matched_folder = _resolve_folder(folder_records, folder)
        folder_chat_ids = set(matched_folder["chat_ids"])

    q_lower = query.strip().lower() if query else None
    chats: list[dict[str, Any]] = []
    for record in all_dialogs:
        if not is_allowed_kind(record["kind"]):
            continue
        if not include_archived and record["archived"]:
            continue
        if folder_chat_ids is not None and record["id"] not in folder_chat_ids:
            continue
        if kind is not None and record["kind"] != kind:
            continue
        if q_lower:
            haystack = " ".join(
                filter(None, [record["title"], record.get("username"), *record.get("usernames", [])])
            ).lower()
            if q_lower not in haystack:
                continue
        chats.append(_public_chat_meta(record, blocked_by_rule=is_chat_blocked(record, rules)))

    return {
        "kind": "chats",
        "count": len(chats),
        "chats": chats,
    }


async def list_topics(
    chat_ref: str,
    limit: int = 50,
    paths: AppPaths | None = None,
) -> dict[str, Any]:
    """List forum topics for an allowed forum supergroup."""
    clamped = min(_clamp_limit(limit, 50), 100)
    resolved = paths or resolve_paths()

    async with open_client(resolved) as client:
        target = await _resolve_single_chat(client, resolved, chat_ref)
        chat_meta = _public_chat_meta(target)

        if not target["is_forum"]:
            return {
                "kind": "topics",
                "chat": chat_meta,
                "is_forum": False,
                "count": 0,
                "topics": [],
                "note": "Chat is not a forum supergroup.",
            }

        peer = target["input_entity"] or target["entity"]
        try:
            resp = await client(
                functions.messages.GetForumTopicsRequest(
                    peer=peer,
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=clamped,
                )
            )
        except Exception as exc:
            _rethrow_telethon_error(exc)

    topics_out: list[dict[str, Any]] = []
    for t in getattr(resp, "topics", []) or []:
        if type(t).__name__ == "ForumTopicDeleted":
            continue
        topics_out.append(
            {
                "topic_id": int(getattr(t, "id")),
                "title": getattr(t, "title", ""),
                "icon_emoji_id": getattr(t, "icon_emoji_id", None),
                "top_message": getattr(t, "top_message", None),
                "unread_count": int(getattr(t, "unread_count", 0) or 0),
                "closed": bool(getattr(t, "closed", False)),
                "pinned": bool(getattr(t, "pinned", False)),
                "date": to_shanghai_iso(getattr(t, "date", None)),
            }
        )

    return {
        "kind": "topics",
        "chat": chat_meta,
        "is_forum": True,
        "count": len(topics_out),
        "topics": topics_out,
    }


def _passes_message_filters(
    msg: Any,
    exclude_bots: bool,
    min_views: int | None,
    has_media: bool,
    has_links: bool,
) -> bool:
    """Apply message-level noise filters before normalization."""
    if exclude_bots:
        if is_service_message(msg):
            return False
        sender = getattr(msg, "sender", None)
        if sender is not None and bool(getattr(sender, "bot", False) or getattr(sender, "is_bot", False)):
            return False
    if min_views is not None:
        views = getattr(msg, "views", None)
        if views is None or int(views) < int(min_views):
            return False
    if has_media and extract_media_summary(msg) is None:
        return False
    if has_links and not extract_links(msg):
        return False
    return True


def _apply_rules_and_merge(
    items: list[dict[str, Any]],
    rules: dict[str, Any] | None,
    drop_noise: bool,
    limit: int,
    raw_hit_limit: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """Merge album messages, attach noise_flags, optionally drop noise, and apply logical limit."""
    merged = merge_grouped_messages(items)
    if rules is not None:
        for item in merged:
            item["noise_flags"] = detect_noise_flags(item, rules)
    if drop_noise:
        merged = [item for item in merged if not item.get("noise_flags")]
    hit_limit = len(merged) > limit or raw_hit_limit
    return merged[:limit], hit_limit


async def _scan_chat_messages(
    client: Any,
    entity: Any,
    chat_id: int,
    *,
    chat_username: str | None = None,
    entity_id: int | None = None,
    since_dt: Any = None,
    until_dt: Any = None,
    search: str | None = None,
    topic: int | None = None,
    min_id: int | None = None,
    offset_id: int | None = None,
    limit: int = 50,
    max_message_chars: int = 2000,
    exclude_bots: bool = False,
    min_views: int | None = None,
    has_media: bool = False,
    has_links: bool = False,
    rules: dict[str, Any] | None = None,
    drop_noise: bool = False,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Stream, filter, group albums, and flag noise in messages from one allowed chat.

    Returns (items, hit_limit, used_reverse).
    """
    use_reverse = min_id is not None and search is None and offset_id is None
    iter_kwargs: dict[str, Any] = {"reverse": use_reverse}
    if search:
        iter_kwargs["search"] = search
    if topic is not None:
        iter_kwargs["reply_to"] = int(topic)
    if min_id is not None:
        iter_kwargs["min_id"] = int(min_id)
    if offset_id is not None:
        iter_kwargs["offset_id"] = int(offset_id)

    # Buffer raw messages so album photos and dropped noise do not prematurely starve limit.
    scan_cap = min(max(limit * 4, limit + 25), 500)
    url_entity_id = _channel_entity_id_for_url(chat_id, entity_id)
    items: list[dict[str, Any]] = []
    raw_hit_limit = False
    trailing_gid: int | None = None

    try:
        async for msg in client.iter_messages(entity, **iter_kwargs):
            if msg is None:
                continue
            if min_id is not None and int(msg.id) <= int(min_id):
                continue

            msg_date = getattr(msg, "date", None)
            if since_dt is not None and msg_date is not None:
                if msg_date < since_dt:
                    if not use_reverse and not search:
                        break
                    continue
            if until_dt is not None and msg_date is not None and msg_date > until_dt:
                if use_reverse:
                    break
                continue

            if not _passes_message_filters(msg, exclude_bots, min_views, has_media, has_links):
                continue

            norm = normalize_message(
                msg,
                chat_id,
                max_message_chars=max_message_chars,
                chat_username=chat_username,
                entity_id=url_entity_id,
            )
            cur_gid = norm.get("grouped_id")
            if len(items) >= scan_cap:
                if trailing_gid is not None and cur_gid == trailing_gid:
                    items.append(norm)
                    continue
                raw_hit_limit = True
                break

            items.append(norm)
            trailing_gid = cur_gid
    except Exception as exc:
        _rethrow_telethon_error(exc)

    final_items, hit_limit = _apply_rules_and_merge(items, rules, drop_noise, limit, raw_hit_limit)
    return final_items, hit_limit, use_reverse


def _all_msg_ids(items: list[dict[str, Any]]) -> list[int]:
    ids: list[int] = []
    for m in items:
        gids = m.get("grouped_msg_ids") or [m["id"]]
        ids.extend(int(g) for g in gids)
    return ids


async def read_messages(
    chat_ref: str,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    topic: int | None = None,
    min_id: int | None = None,
    offset_id: int | None = None,
    cursor: str | None = None,
    commit: bool = False,
    limit: int = 50,
    max_chars: int = 24000,
    max_message_chars: int = 2000,
    exclude_bots: bool = False,
    min_views: int | None = None,
    has_media: bool = False,
    has_links: bool = False,
    drop_noise: bool = False,
    ignore_rules: bool = False,
    paths: AppPaths | None = None,
) -> dict[str, Any]:
    """Read messages from an allowed channel or group with optional cursor, rules, and budget."""
    clamped = _clamp_limit(limit, 50)
    since_dt = parse_since(since) if since else None
    until_dt = parse_since(until) if until else None
    resolved = paths or resolve_paths()
    rules = _load_rules_dict(resolved, ignore_rules=ignore_rules)

    store: CursorStore | None = CursorStore(resolved.cursors_path) if cursor else None

    async with open_client(resolved) as client:
        target = await _resolve_single_chat(client, resolved, chat_ref)
        chat_meta = _public_chat_meta(target)
        chat_id = target["id"]

        effective_min_id = min_id
        if store is not None and effective_min_id is None:
            cursor_entry = store.get(cursor, chat_id)
            effective_min_id = int(cursor_entry["last_message_id"]) if cursor_entry is not None else 0

        items, hit_limit, used_reverse = await _scan_chat_messages(
            client,
            target["entity"],
            chat_id,
            chat_username=target.get("username"),
            entity_id=target.get("entity_id"),
            since_dt=since_dt,
            until_dt=until_dt,
            search=search,
            topic=topic,
            min_id=effective_min_id,
            offset_id=offset_id,
            limit=clamped,
            max_message_chars=max_message_chars,
            exclude_bots=exclude_bots,
            min_views=min_views,
            has_media=has_media,
            has_links=has_links,
            rules=rules,
            drop_noise=drop_noise,
        )

    kept, budget_truncated, _ = apply_budget(items, max_chars=max_chars)
    truncated = budget_truncated or hit_limit

    next_offset_id = None
    next_min_id = None
    if truncated and kept:
        tail_ids = kept[-1].get("grouped_msg_ids") or [kept[-1]["id"]]
        if used_reverse:
            next_min_id = max(int(g) for g in tail_ids)
        else:
            next_offset_id = min(int(g) for g in tail_ids)

    all_kept_ids = _all_msg_ids(kept)
    highest_id = max(all_kept_ids, default=None)
    highest_date = None
    if highest_id is not None:
        for m in kept:
            gids = [int(g) for g in (m.get("grouped_msg_ids") or [m["id"]])]
            if highest_id in gids:
                highest_date = m.get("date")
                break

    committed = False
    staged = False
    if store is not None and highest_id is not None:
        if commit:
            store.set(cursor, chat_id, highest_id, highest_date)
            committed = True
        elif search is None:
            staged = store.stage(cursor, chat_id, highest_id, highest_date) is not None

    return {
        "kind": "read",
        "chat": chat_meta,
        "count": len(kept),
        "truncated": truncated,
        "has_more": truncated,
        "reverse": used_reverse,
        "next_offset_id": next_offset_id,
        "next_min_id": next_min_id,
        "cursor": cursor,
        "committed": committed,
        "staged": staged,
        "messages": kept,
    }


async def read_thread(
    chat_ref: str,
    message_id: int,
    limit: int = 50,
    max_chars: int = 24000,
    max_message_chars: int = 2000,
    paths: AppPaths | None = None,
) -> dict[str, Any]:
    """Read discussion replies for a channel post or group message."""
    clamped = _clamp_limit(limit, 50)
    resolved = paths or resolve_paths()

    async with open_client(resolved) as client:
        target = await _resolve_single_chat(client, resolved, chat_ref)
        chat_meta = _public_chat_meta(target)
        entity = target["entity"]
        url_entity_id = _channel_entity_id_for_url(target["id"], target.get("entity_id"))

        try:
            root_msg = await client.get_messages(entity, ids=int(message_id))
        except Exception as exc:
            _rethrow_telethon_error(exc)

        if root_msg is None:
            raise LookupError(f"Message {message_id} not found in {chat_meta['title'] or chat_meta['id']}")

        root_norm = normalize_message(
            root_msg,
            target["id"],
            max_message_chars=max_message_chars,
            chat_username=target.get("username"),
            entity_id=url_entity_id,
        )
        items: list[dict[str, Any]] = []
        hit_limit = False
        thread_status = "ok"

        if target["kind"] == "channel":
            peer = target["input_entity"] or entity
            try:
                disc = await client(
                    functions.messages.GetDiscussionMessageRequest(peer=peer, msg_id=int(message_id))
                )
            except (
                errors.MsgIdInvalidError,
                errors.ChatAdminRequiredError,
                errors.ChannelPrivateError,
                errors.RPCError,
            ) as exc:
                translated = translate_telethon_error(exc)
                if translated is not exc:
                    raise translated from exc
                if isinstance(exc, errors.FloodWaitError):
                    _rethrow_telethon_error(exc)
                disc = None
                thread_status = f"unavailable:{type(exc).__name__}"
            except Exception as exc:
                _rethrow_telethon_error(exc)

            if disc is not None:
                disc_messages = getattr(disc, "messages", None) or []
                disc_chats = {int(c.id): c for c in (getattr(disc, "chats", None) or []) if hasattr(c, "id")}
                if not disc_messages:
                    thread_status = "no_discussion_messages"
                else:
                    anchor = disc_messages[0]
                    disc_peer_obj = getattr(anchor, "peer_id", None)
                    disc_channel_id = getattr(disc_peer_obj, "channel_id", None) or getattr(
                        disc_peer_obj, "chat_id", None
                    )
                    disc_chat = disc_chats.get(int(disc_channel_id)) if disc_channel_id is not None else None
                    if disc_chat is not None:
                        assert_allowed_entity(disc_chat)
                    disc_peer = disc_chat or disc_peer_obj or entity
                    disc_chat_id = utils.get_peer_id(disc_peer_obj) if disc_peer_obj is not None else target["id"]
                    disc_username = getattr(disc_chat, "username", None) if disc_chat is not None else None
                    disc_url_eid = _channel_entity_id_for_url(
                        disc_chat_id, getattr(disc_chat, "id", disc_channel_id)
                    )
                    try:
                        async for reply in client.iter_messages(
                            disc_peer, reply_to=int(anchor.id), reverse=True
                        ):
                            if reply is None or int(reply.id) == int(anchor.id):
                                continue
                            items.append(
                                normalize_message(
                                    reply,
                                    disc_chat_id,
                                    max_message_chars=max_message_chars,
                                    chat_username=disc_username,
                                    entity_id=disc_url_eid,
                                )
                            )
                            if len(items) >= clamped:
                                hit_limit = True
                                break
                    except (errors.MsgIdInvalidError, errors.ChannelPrivateError) as exc:
                        thread_status = f"unavailable:{type(exc).__name__}"
                    except Exception as exc:
                        _rethrow_telethon_error(exc)
        else:
            try:
                async for reply in client.iter_messages(entity, reply_to=int(message_id), reverse=True):
                    if reply is None or int(reply.id) == int(message_id):
                        continue
                    items.append(
                        normalize_message(
                            reply,
                            target["id"],
                            max_message_chars=max_message_chars,
                            chat_username=target.get("username"),
                            entity_id=url_entity_id,
                        )
                    )
                    if len(items) >= clamped:
                        hit_limit = True
                        break
            except Exception as exc:
                _rethrow_telethon_error(exc)

    kept, budget_truncated, budget_cursor = apply_budget(items, max_chars=max_chars)
    truncated = budget_truncated or hit_limit

    return {
        "kind": "thread",
        "chat": chat_meta,
        "thread_status": thread_status,
        "root_message": root_norm,
        "count": len(kept),
        "truncated": truncated,
        "next_min_id": budget_cursor if budget_truncated else (kept[-1]["id"] if truncated and kept else None),
        "messages": kept,
    }


async def digest_folder(
    folder_name: str,
    since: str = "24h",
    per_chat_limit: int = 15,
    cursor: str | None = None,
    commit: bool = False,
    exclude_bots: bool = False,
    min_views: int | None = None,
    has_media: bool = False,
    has_links: bool = False,
    drop_noise: bool = False,
    ignore_rules: bool = False,
    no_dedup: bool = False,
    max_chars: int = 30000,
    max_message_chars: int = 2000,
    paths: AppPaths | None = None,
) -> dict[str, Any]:
    """Digest recent or cursor-incremental messages across all allowed chats in a folder."""
    clamped_per_chat = _clamp_limit(per_chat_limit, 15)
    since_dt = parse_since(since) if since else None
    resolved = paths or resolve_paths()
    rules = _load_rules_dict(resolved, ignore_rules=ignore_rules)
    store: CursorStore | None = CursorStore(resolved.cursors_path) if cursor else None

    skipped_blocked_chats = 0

    async with open_client(resolved) as client:
        all_dialogs, folder_records, _ = await _collect_dialogs_and_folders(client, paths=resolved)
        matched_folder = _resolve_folder(folder_records, folder_name)
        allowed_ids = set(matched_folder["chat_ids"])

        folder_chats = [
            d for d in all_dialogs if d["id"] in allowed_ids and is_allowed_kind(d["kind"])
        ]

        raw_chat_blocks: list[dict[str, Any]] = []
        scanned_count = 0
        for chat_record in folder_chats:
            assert_allowed_entity(chat_record["entity"], chat_record.get("dialog"))
            if rules is not None and is_chat_blocked(chat_record, rules):
                skipped_blocked_chats += 1
                continue

            if scanned_count > 0:
                await asyncio.sleep(_DIGEST_SLEEP_SECONDS)
            scanned_count += 1

            chat_id = chat_record["id"]
            effective_min_id = None
            if store is not None:
                entry = store.get(cursor, chat_id)
                effective_min_id = int(entry["last_message_id"]) if entry is not None else 0

            items, hit_limit, _ = await _scan_chat_messages(
                client,
                chat_record["entity"],
                chat_id,
                chat_username=chat_record.get("username"),
                entity_id=chat_record.get("entity_id"),
                since_dt=since_dt,
                min_id=effective_min_id,
                limit=clamped_per_chat,
                max_message_chars=max_message_chars,
                exclude_bots=exclude_bots,
                min_views=min_views,
                has_media=has_media,
                has_links=has_links,
                rules=rules,
                drop_noise=drop_noise,
            )
            if not items:
                continue

            raw_chat_blocks.append(
                {
                    "chat": _public_chat_meta(chat_record),
                    "count": len(items),
                    "hit_limit": hit_limit,
                    "messages": items,
                }
            )

    # Remember each scanned message's highest album id and date before dedup can
    # drop duplicate blocks, so collapsed messages still advance their source chat.
    scanned_marks: dict[tuple[int, int], tuple[int, Any]] = {}
    scanned_chat_ids: list[int] = []
    for block in raw_chat_blocks:
        block_chat_id = int(block["chat"]["id"])
        scanned_chat_ids.append(block_chat_id)
        for msg in block["messages"]:
            scanned_marks[(block_chat_id, int(msg["id"]))] = (
                max(_all_msg_ids([msg])),
                msg.get("date"),
            )

    dedup_collapsed = 0
    if not no_dedup and raw_chat_blocks:
        raw_chat_blocks, dedup_collapsed = dedup_digest_chats(raw_chat_blocks)

    kept_chats: list[dict[str, Any]] = []
    total_messages = 0
    global_truncated = False
    used_chars = 256
    staged_any = False
    delivered_marks: dict[int, tuple[int, Any]] = {}

    def _mark_delivered(chat_id: int, msg_id: int) -> None:
        mark = scanned_marks.get((chat_id, msg_id))
        if mark is None:
            return
        current = delivered_marks.get(chat_id)
        if current is None or mark[0] > current[0]:
            delivered_marks[chat_id] = mark

    for chat_idx, entry in enumerate(raw_chat_blocks):
        chat_meta = entry["chat"]
        items = entry["messages"]
        chat_overhead = serialized_len({"chat": chat_meta, "count": 0, "messages": []}) + 64
        remaining = max_chars - used_chars - chat_overhead

        if chat_idx == 0 and remaining <= 0:
            kept_msgs = [items[0]]
            budget_cut = len(items) > 1
        elif remaining <= 0:
            global_truncated = True
            break
        else:
            kept_msgs, budget_cut, _ = apply_budget(items, max_chars=remaining)

        chat_truncated = budget_cut or bool(entry.get("hit_limit"))
        if budget_cut:
            global_truncated = True

        all_ids = _all_msg_ids(kept_msgs)
        highest_id = max(all_ids, default=None)
        oldest_id = min(all_ids, default=None)

        delivered_chat_id = int(chat_meta["id"])
        for m in kept_msgs:
            _mark_delivered(delivered_chat_id, int(m["id"]))
            for ref in m.get("also_in") or ():
                ref_chat_id = ref.get("chat_id")
                ref_msg_id = ref.get("id")
                if ref_chat_id is None or ref_msg_id is None:
                    continue
                try:
                    _mark_delivered(int(ref_chat_id), int(ref_msg_id))
                except (TypeError, ValueError):
                    continue

        chat_payload = {
            "chat": chat_meta,
            "count": len(kept_msgs),
            "truncated": chat_truncated,
            "highest_id": highest_id,
            "oldest_id": oldest_id,
            "messages": kept_msgs,
        }
        kept_chats.append(chat_payload)
        total_messages += len(kept_msgs)
        used_chars += serialized_len(chat_payload) + 1

        if budget_cut:
            if chat_idx + 1 < len(raw_chat_blocks):
                global_truncated = True
            break

    if store is not None:
        for scan_chat_id in scanned_chat_ids:
            mark = delivered_marks.get(scan_chat_id)
            if mark is None:
                continue
            mark_id, mark_date = mark
            if commit:
                store.set(cursor, scan_chat_id, mark_id, mark_date)
            elif store.stage(cursor, scan_chat_id, mark_id, mark_date) is not None:
                staged_any = True

    return {
        "kind": "digest",
        "folder": matched_folder["title"],
        "since": since,
        "scanned_chats": scanned_count,
        "skipped_blocked_chats": skipped_blocked_chats,
        "active_chats": len(kept_chats),
        "total_messages": total_messages,
        "dedup_collapsed": dedup_collapsed,
        "truncated": global_truncated,
        "cursor": cursor,
        "committed": bool(store is not None and commit and total_messages > 0),
        "staged": bool(store is not None and not commit and staged_any),
        "chats": kept_chats,
    }


def sanitize_filename(name: str | None, fallback: str = "file") -> str:
    """Sanitize a filename against path traversal and Windows reserved characters."""
    if not name:
        return fallback
    base = name.replace("\\", "/").split("/")[-1]
    base = base.replace("..", "_")
    cleaned = _WIN_INVALID_CHARS_RE.sub("_", base).strip(" .")
    if not cleaned:
        return fallback
    stem = cleaned.split(".")[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 120:
        if "." in cleaned:
            prefix, ext = cleaned.rsplit(".", 1)
            cleaned = f"{prefix[:100]}.{ext[:18]}"
        else:
            cleaned = cleaned[:120]
    return cleaned


async def download_media(
    chat_ref: str,
    message_ids: list[int],
    out_dir: Path | str,
    max_size_mb: float = 25.0,
    paths: AppPaths | None = None,
) -> dict[str, Any]:
    """Download media attachments from specific messages in an allowed chat."""
    if not message_ids:
        raise ValueError("At least one message_id must be provided")
    if max_size_mb <= 0:
        raise ValueError("max_size_mb must be positive")

    max_bytes = int(max_size_mb * 1024 * 1024)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    resolved = paths or resolve_paths()

    files_out: list[dict[str, Any]] = []
    skipped_out: list[dict[str, Any]] = []

    async with open_client(resolved) as client:
        target = await _resolve_single_chat(client, resolved, chat_ref)
        chat_meta = _public_chat_meta(target)
        chat_id = target["id"]
        abs_chat_id = abs(int(chat_id))

        try:
            msgs = await client.get_messages(target["entity"], ids=[int(m) for m in message_ids])
        except Exception as exc:
            _rethrow_telethon_error(exc)

        if not isinstance(msgs, list):
            msgs = [msgs]

        for req_id, msg in zip(message_ids, msgs):
            if msg is None:
                skipped_out.append({"message_id": int(req_id), "reason": "message_not_found"})
                continue

            media_summary = extract_media_summary(msg)
            file_obj = getattr(msg, "file", None)
            if media_summary is None and file_obj is None:
                skipped_out.append({"message_id": int(msg.id), "reason": "no_media"})
                continue

            if media_summary and media_summary.get("kind") == "webpage" and file_obj is None:
                skipped_out.append({"message_id": int(msg.id), "reason": "webpage_preview_only"})
                continue

            declared_size = getattr(file_obj, "size", None) if file_obj is not None else None
            if declared_size is None and media_summary is not None:
                declared_size = media_summary.get("size_bytes")
            if declared_size is not None and int(declared_size) > max_bytes:
                skipped_out.append(
                    {
                        "message_id": int(msg.id),
                        "reason": f"exceeds_max_size ({declared_size} > {max_bytes} bytes)",
                    }
                )
                continue

            orig_name = getattr(file_obj, "name", None) if file_obj is not None else None
            if not orig_name and media_summary is not None:
                orig_name = media_summary.get("filename")
            ext = getattr(file_obj, "ext", None) if file_obj is not None else None
            if not orig_name:
                kind_label = (media_summary or {}).get("kind", "media")
                orig_name = f"{kind_label}{ext or ''}"

            safe_name = sanitize_filename(orig_name, fallback=f"msg_{msg.id}")
            target_file = out_path / f"{abs_chat_id}_{int(msg.id)}_{safe_name}"

            try:
                downloaded = await client.download_media(msg, file=str(target_file))
            except Exception as exc:
                _rethrow_telethon_error(exc)

            if not downloaded:
                skipped_out.append({"message_id": int(msg.id), "reason": "download_returned_none"})
                continue

            saved_path = Path(downloaded)
            actual_size = saved_path.stat().st_size if saved_path.exists() else 0
            if actual_size > max_bytes:
                if saved_path.exists():
                    saved_path.unlink()
                skipped_out.append(
                    {
                        "message_id": int(msg.id),
                        "reason": f"exceeds_max_size ({actual_size} > {max_bytes} bytes)",
                    }
                )
                continue

            files_out.append(
                {
                    "message_id": int(msg.id),
                    "path": str(saved_path),
                    "kind": (media_summary or {}).get("kind", "media"),
                    "mime_type": (media_summary or {}).get("mime_type")
                    or (getattr(file_obj, "mime_type", None) if file_obj else None),
                    "size_bytes": actual_size,
                }
            )

    return {
        "kind": "media",
        "chat": chat_meta,
        "out_dir": str(out_path),
        "files": files_out,
        "skipped": skipped_out,
    }
