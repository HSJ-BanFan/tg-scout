"""Pure extraction, filtering, grouping, deduplication, budget-trimming, and output formatting helpers."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    SHANGHAI_TZ = timezone(timedelta(hours=8))

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRAILING_FOOTER_LINE_RE = re.compile(
    r"^\s*(?:[👉🔗📢📡🔔💬🚀📌✨•·\-—|]+)?\s*"
    r"(?:(?:via|from|source|channel|join|subscribe|来源|来自|频道|关注|转自)[:：\s]*)?"
    r"(?:(?:https?://)?t\.me/\S+|@[A-Za-z0-9_]{3,})\s*$",
    re.IGNORECASE,
)
_TRAILING_INLINE_FOOTER_RE = re.compile(
    r"(?:\s+(?:[👉🔗📢📡🔔💬🚀📌✨•·\-—|]+\s*)?(?:via\s+)?(?:https?://)?t\.me/\S+|\s+@[A-Za-z0-9_]{4,})\s*$",
    re.IGNORECASE,
)


def to_shanghai_iso(dt: datetime | None) -> str | None:
    """Convert a datetime to an Asia/Shanghai (+08:00) ISO-8601 string."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SHANGHAI_TZ).isoformat()


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """Parse a relative duration (30m, 24h, 7d, 2w) or ISO date/datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Time value must be a non-empty string")
    raw = value.strip()

    match = _DURATION_RE.match(raw)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        if amount <= 0:
            raise ValueError(f"Relative duration must be positive: {value!r}")
        unit_map = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }
        ref_now = now if now is not None else datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        return ref_now - unit_map[unit]

    if _DATE_ONLY_RE.match(raw):
        parsed_date = datetime.strptime(raw, "%Y-%m-%d")
        return parsed_date.replace(tzinfo=SHANGHAI_TZ)

    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(iso_candidate)
    except ValueError as exc:
        raise ValueError(
            f"Invalid time specification {value!r}; expected e.g. '30m', '24h', '7d', '2w', 'YYYY-MM-DD', or ISO-8601"
        ) from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed


def build_message_url(
    chat_id: int,
    message_id: int,
    username: str | None = None,
    entity_id: int | None = None,
) -> str | None:
    """Construct a public or private t.me link for a channel/supergroup message."""
    if username:
        clean_uname = str(username).strip().lstrip("@")
        if clean_uname:
            return f"https://t.me/{clean_uname}/{int(message_id)}"

    if entity_id is not None and int(entity_id) > 0:
        return f"https://t.me/c/{int(entity_id)}/{int(message_id)}"

    cid_int = int(chat_id)
    if cid_int < -1000000000000:
        internal_id = abs(cid_int) - 1000000000000
        return f"https://t.me/c/{internal_id}/{int(message_id)}"

    cid_str = str(cid_int)
    if cid_str.startswith("-100") and len(cid_str) > 4:
        return f"https://t.me/c/{int(cid_str[4:])}/{int(message_id)}"

    return None


def _get_message_text(message: Any) -> str:
    """Extract raw message text from a Telethon Message or mock object."""
    for attr in ("raw_text", "message", "text"):
        val = getattr(message, attr, None)
        if isinstance(val, str):
            return val
    return ""


def _slice_utf16(text: str, offset: int, length: int) -> str:
    """Slice text using Telegram UTF-16 code-unit offsets."""
    if offset < 0 or length <= 0 or not text:
        return ""
    try:
        encoded = text.encode("utf-16-le")
        start = offset * 2
        end = (offset + length) * 2
        if start >= len(encoded):
            return ""
        return encoded[start:end].decode("utf-16-le", errors="ignore")
    except Exception:
        return text[offset : offset + length]


def extract_links(message: Any) -> list[str]:
    """Extract deduplicated URLs from message entities and webpage previews."""
    links: list[str] = []
    seen: set[str] = set()

    def _add(url: Any) -> None:
        if isinstance(url, str):
            cleaned = url.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                links.append(cleaned)

    text = _get_message_text(message)
    entities = getattr(message, "entities", None) or []
    for ent in entities:
        ent_name = type(ent).__name__
        ent_url = getattr(ent, "url", None)
        if ent_name == "MessageEntityTextUrl" or ent_url:
            _add(ent_url)
        elif ent_name == "MessageEntityUrl":
            offset = int(getattr(ent, "offset", 0) or 0)
            length = int(getattr(ent, "length", 0) or 0)
            _add(_slice_utf16(text, offset, length))

    media = getattr(message, "media", None)
    webpage = getattr(media, "webpage", None) if media is not None else None
    if webpage is not None:
        _add(getattr(webpage, "url", None))

    return links


def _find_attr(attributes: list[Any], name: str) -> Any | None:
    """Find an attribute instance by TL class name."""
    for attr in attributes:
        if type(attr).__name__ == name:
            return attr
    return None


def _extract_photo_size(photo: Any, file_obj: Any) -> int | None:
    """Best-effort byte size extraction for a Telegram Photo."""
    if file_obj is not None and getattr(file_obj, "size", None) is not None:
        return int(file_obj.size)
    sizes = getattr(photo, "sizes", None) or []
    best: int | None = None
    for s in sizes:
        sz = getattr(s, "size", None)
        if isinstance(sz, int):
            best = sz if best is None else max(best, sz)
    return best


def extract_media_summary(message: Any) -> dict[str, Any] | None:
    """Extract a compact metadata summary for message media, or None."""
    media = getattr(message, "media", None)
    if media is None:
        return None

    media_type = type(media).__name__
    if media_type == "MessageMediaEmpty":
        return None

    file_obj = getattr(message, "file", None)

    webpage = getattr(media, "webpage", None)
    if media_type == "MessageMediaWebPage" or webpage is not None:
        if webpage is None or type(webpage).__name__ == "WebPageEmpty":
            return None
        title = getattr(webpage, "title", None)
        url = getattr(webpage, "url", None)
        if not title and not url:
            return None
        return {
            "kind": "webpage",
            "filename": None,
            "mime_type": None,
            "size_bytes": None,
            "title": title,
            "url": url,
        }

    photo = getattr(media, "photo", None)
    if media_type == "MessageMediaPhoto" or photo is not None:
        return {
            "kind": "photo",
            "filename": getattr(file_obj, "name", None) if file_obj else None,
            "mime_type": (getattr(file_obj, "mime_type", None) if file_obj else None) or "image/jpeg",
            "size_bytes": _extract_photo_size(photo, file_obj),
        }

    doc = getattr(media, "document", None)
    if media_type == "MessageMediaDocument" or doc is not None:
        attrs = list(getattr(doc, "attributes", None) or [])
        mime_type = getattr(doc, "mime_type", None) or (
            getattr(file_obj, "mime_type", None) if file_obj else None
        )
        size_bytes = getattr(doc, "size", None)
        if size_bytes is None and file_obj is not None:
            size_bytes = getattr(file_obj, "size", None)

        fname_attr = _find_attr(attrs, "DocumentAttributeFilename")
        filename = getattr(fname_attr, "file_name", None) or (
            getattr(file_obj, "name", None) if file_obj else None
        )

        audio_attr = _find_attr(attrs, "DocumentAttributeAudio")
        video_attr = _find_attr(attrs, "DocumentAttributeVideo")
        sticker_attr = _find_attr(attrs, "DocumentAttributeSticker")

        if sticker_attr is not None or mime_type == "application/x-tgsticker" or getattr(message, "sticker", None):
            kind = "sticker"
        elif audio_attr is not None:
            kind = "voice" if getattr(audio_attr, "voice", False) else "audio"
        elif getattr(message, "voice", None):
            kind = "voice"
        elif getattr(message, "audio", None):
            kind = "audio"
        elif video_attr is not None or getattr(message, "video", None) or (
            isinstance(mime_type, str) and mime_type.startswith("video/")
        ):
            kind = "video"
        else:
            kind = "document"

        return {
            "kind": kind,
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": int(size_bytes) if size_bytes is not None else None,
        }

    if file_obj is not None:
        mime_type = getattr(file_obj, "mime_type", None)
        kind = "document"
        if isinstance(mime_type, str):
            if mime_type.startswith("image/"):
                kind = "photo"
            elif mime_type.startswith("video/"):
                kind = "video"
            elif mime_type.startswith("audio/"):
                kind = "audio"
        size_bytes = getattr(file_obj, "size", None)
        return {
            "kind": kind,
            "filename": getattr(file_obj, "name", None),
            "mime_type": mime_type,
            "size_bytes": int(size_bytes) if size_bytes is not None else None,
        }

    return None


def extract_reactions(message: Any) -> dict[str, int]:
    """Extract emoji/custom-reaction counts from message.reactions.results."""
    reactions = getattr(message, "reactions", None)
    results = getattr(reactions, "results", None) or []
    counts: dict[str, int] = {}
    for item in results:
        count = int(getattr(item, "count", 0) or 0)
        if count <= 0:
            continue
        reaction = getattr(item, "reaction", None)
        if reaction is None:
            continue
        emoticon = getattr(reaction, "emoticon", None)
        if emoticon:
            key = str(emoticon)
        elif getattr(reaction, "document_id", None) is not None:
            key = f"custom:{reaction.document_id}"
        else:
            key = str(reaction)
        counts[key] = counts.get(key, 0) + count
    return counts


def _extract_sender(message: Any) -> dict[str, Any]:
    """Extract compact sender metadata without triggering network calls."""
    sender = getattr(message, "sender", None)
    post_author = getattr(message, "post_author", None)
    if sender is None:
        return {
            "id": None,
            "name": post_author,
            "username": None,
            "is_bot": False,
        }

    first = getattr(sender, "first_name", None) or ""
    last = getattr(sender, "last_name", None) or ""
    full_name = f"{first} {last}".strip()
    name = full_name or getattr(sender, "title", None) or getattr(sender, "name", None) or post_author
    return {
        "id": getattr(sender, "id", None),
        "name": name,
        "username": getattr(sender, "username", None),
        "is_bot": bool(getattr(sender, "bot", False) or getattr(sender, "is_bot", False)),
    }


def _extract_forward_from(message: Any) -> str | None:
    """Extract forward source attribution if present."""
    fwd = getattr(message, "fwd_from", None) or getattr(message, "forward", None)
    if fwd is None:
        return None
    for attr in ("from_name", "post_author", "saved_from_name"):
        val = getattr(fwd, attr, None)
        if val:
            return str(val)
    fwd_chat = getattr(fwd, "chat", None)
    if fwd_chat is not None and getattr(fwd_chat, "title", None):
        return str(fwd_chat.title)
    fwd_sender = getattr(fwd, "sender", None)
    if fwd_sender is not None:
        return (
            getattr(fwd_sender, "username", None)
            or getattr(fwd_sender, "first_name", None)
            or getattr(fwd_sender, "title", None)
        )
    from_id = getattr(fwd, "from_id", None)
    if from_id is not None:
        for id_attr in ("channel_id", "chat_id", "user_id"):
            peer_num = getattr(from_id, id_attr, None)
            if peer_num is not None:
                return f"{id_attr}:{peer_num}"
    return None


def _extract_reply_and_topic(message: Any) -> tuple[int | None, int | None]:
    """Extract reply_to_msg_id and forum topic_id."""
    reply_to = getattr(message, "reply_to", None)
    if reply_to is not None:
        reply_to_msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if getattr(reply_to, "forum_topic", False):
            topic_id = getattr(reply_to, "reply_to_top_id", None) or reply_to_msg_id
        else:
            topic_id = getattr(message, "topic_id", None)
        return reply_to_msg_id, topic_id
    return getattr(message, "reply_to_msg_id", None), getattr(message, "topic_id", None)


def is_service_message(message: Any) -> bool:
    """Return True if the message is a Telegram service action (join/pin/etc.)."""
    return getattr(message, "action", None) is not None


def normalize_message(
    message: Any,
    chat_id: int,
    max_message_chars: int = 2000,
    *,
    chat_username: str | None = None,
    entity_id: int | None = None,
) -> dict[str, Any]:
    """Normalize a Telethon Message or mock object into a compact serializable dict."""
    raw_text = _get_message_text(message)
    text_truncated = False
    text = raw_text
    if max_message_chars > 0 and len(raw_text) > max_message_chars:
        text_truncated = True
        text = raw_text[: max(0, max_message_chars - 1)] + "…"

    reply_to_msg_id, topic_id = _extract_reply_and_topic(message)
    replies_obj = getattr(message, "replies", None)
    if isinstance(replies_obj, int):
        replies_count: int | None = replies_obj
    else:
        replies_count = getattr(replies_obj, "replies", None)

    msg_id = int(getattr(message, "id"))
    media = extract_media_summary(message)
    raw_grouped_id = getattr(message, "grouped_id", None)
    grouped_id = int(raw_grouped_id) if raw_grouped_id is not None else None

    return {
        "id": msg_id,
        "date": to_shanghai_iso(getattr(message, "date", None)),
        "chat_id": int(chat_id),
        "url": build_message_url(
            int(chat_id),
            msg_id,
            username=chat_username,
            entity_id=entity_id,
        ),
        "grouped_id": grouped_id,
        "grouped_msg_ids": [msg_id],
        "sender": _extract_sender(message),
        "text": text,
        "text_truncated": text_truncated,
        "links": extract_links(message),
        "reply_to_msg_id": reply_to_msg_id,
        "topic_id": topic_id,
        "forward_from": _extract_forward_from(message),
        "views": getattr(message, "views", None),
        "forwards": getattr(message, "forwards", None),
        "replies_count": replies_count,
        "reactions": extract_reactions(message),
        "media": media,
        "media_items": [media] if media is not None else [],
        "noise_flags": [],
    }


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values:
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _max_optional_int(values: list[Any]) -> int | None:
    nums = [int(v) for v in values if v is not None]
    return max(nums) if nums else None


def merge_grouped_messages(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge album messages sharing a non-None grouped_id while preserving order."""
    if not items:
        return []

    buckets: dict[int, list[dict[str, Any]]] = {}
    ordered_slots: list[tuple[str, Any]] = []

    for item in items:
        gid = item.get("grouped_id")
        if gid is None:
            ordered_slots.append(("single", item))
        else:
            gid_int = int(gid)
            if gid_int not in buckets:
                buckets[gid_int] = []
                ordered_slots.append(("group", gid_int))
            buckets[gid_int].append(item)

    merged_out: list[dict[str, Any]] = []
    for kind, payload in ordered_slots:
        if kind == "single":
            merged_out.append(payload)
            continue

        group_items = buckets[payload]
        if len(group_items) == 1:
            merged_out.append(group_items[0])
            continue

        anchor = next(
            (it for it in group_items if (it.get("text") or "").strip()),
            group_items[0],
        )
        merged = dict(anchor)

        all_ids: set[int] = set()
        all_links: list[str] = []
        all_media: list[dict[str, Any]] = []
        all_flags: list[str] = []
        merged_reactions: dict[str, int] = {}

        for it in group_items:
            raw_ids = it.get("grouped_msg_ids") or [it["id"]]
            for mid in raw_ids:
                all_ids.add(int(mid))
            all_links.extend(it.get("links") or [])
            it_media_items = it.get("media_items")
            if it_media_items is None:
                it_media_items = [it["media"]] if it.get("media") is not None else []
            all_media.extend(it_media_items)
            all_flags.extend(it.get("noise_flags") or [])
            for emoji, cnt in (it.get("reactions") or {}).items():
                merged_reactions[emoji] = merged_reactions.get(emoji, 0) + int(cnt)

        merged["grouped_msg_ids"] = sorted(all_ids)
        merged["links"] = _dedupe_preserve_order(all_links)
        merged["media_items"] = all_media
        merged["media"] = all_media[0] if all_media else None
        merged["views"] = _max_optional_int([it.get("views") for it in group_items])
        merged["forwards"] = _max_optional_int([it.get("forwards") for it in group_items])
        merged["replies_count"] = _max_optional_int([it.get("replies_count") for it in group_items])
        merged["reactions"] = merged_reactions
        merged["noise_flags"] = _dedupe_preserve_order(all_flags)
        merged_out.append(merged)

    return merged_out


def _strip_channel_footers(text: str) -> str:
    """Strip trailing @channel / t.me/... promo footers before dedup comparison."""
    if not text:
        return ""
    lines = text.strip().splitlines()
    while lines:
        last = lines[-1].strip()
        if not last or _TRAILING_FOOTER_LINE_RE.match(last):
            lines.pop()
            continue
        break
    cleaned = "\n".join(lines).strip()
    while cleaned:
        updated = _TRAILING_INLINE_FOOTER_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _normalize_for_dedup(text: str) -> str:
    stripped = _strip_channel_footers(text)
    if not stripped:
        return ""
    return re.sub(r"[\s*_`~#]+", " ", stripped).strip().casefold()


def _char_trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 3:
        return {compact} if compact else set()
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _trigram_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _engagement_score(msg: dict[str, Any]) -> tuple[int, int, int]:
    return (
        int(msg.get("views") or 0),
        int(msg.get("forwards") or 0),
        len(msg.get("reactions") or {}),
    )


def dedup_digest_chats(chat_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Collapse cross-channel duplicate news in digest blocks into representative.also_in."""
    if not chat_blocks:
        return [], 0

    records: list[dict[str, Any]] = []
    for block_idx, block in enumerate(chat_blocks):
        chat_meta = block.get("chat") or {}
        for msg_idx, msg in enumerate(block.get("messages") or []):
            norm = _normalize_for_dedup(msg.get("text") or "")
            exact_hash = hashlib.sha1(norm.encode("utf-8")).hexdigest() if len(norm) >= 15 else None
            trigrams = _char_trigrams(norm) if len(norm) >= 30 else set()
            records.append(
                {
                    "block_idx": block_idx,
                    "msg_idx": msg_idx,
                    "chat": chat_meta,
                    "msg": msg,
                    "norm": norm,
                    "norm_len": len(norm),
                    "hash": exact_hash,
                    "trigrams": trigrams,
                }
            )

    # Union-find / cluster grouping across comparable records
    clusters: list[list[int]] = []
    hash_to_cluster: dict[str, int] = {}

    for idx, rec in enumerate(records):
        if rec["hash"] is None:
            clusters.append([idx])
            continue

        matched_cluster: int | None = hash_to_cluster.get(rec["hash"])
        if matched_cluster is None and rec["trigrams"]:
            for c_idx, member_indices in enumerate(clusters):
                rep_rec = records[member_indices[0]]
                if not rep_rec["trigrams"]:
                    continue
                min_len = min(rec["norm_len"], rep_rec["norm_len"])
                max_len = max(rec["norm_len"], rep_rec["norm_len"])
                if max_len > 0 and (min_len / max_len) < 0.65:
                    continue
                if _trigram_jaccard(rec["trigrams"], rep_rec["trigrams"]) >= 0.82:
                    matched_cluster = c_idx
                    break

        if matched_cluster is None:
            c_idx = len(clusters)
            clusters.append([idx])
            hash_to_cluster[rec["hash"]] = c_idx
        else:
            clusters[matched_cluster].append(idx)
            hash_to_cluster.setdefault(rec["hash"], matched_cluster)

    dropped_indices: set[int] = set()
    collapsed_count = 0

    for member_indices in clusters:
        if len(member_indices) <= 1:
            continue
        # Highest engagement wins; tie breaks by earliest appearance.
        rep_idx = max(
            member_indices,
            key=lambda i: (_engagement_score(records[i]["msg"]), -i),
        )
        rep_msg = records[rep_idx]["msg"]
        also_in = list(rep_msg.get("also_in") or [])

        for i in member_indices:
            if i == rep_idx:
                continue
            dropped_indices.add(i)
            collapsed_count += 1
            dup_chat = records[i]["chat"]
            dup_msg = records[i]["msg"]
            also_in.append(
                {
                    "title": dup_chat.get("title"),
                    "username": dup_chat.get("username"),
                    "chat_id": dup_chat.get("id"),
                    "id": dup_msg.get("id"),
                    "url": dup_msg.get("url"),
                    "views": dup_msg.get("views"),
                }
            )
        rep_msg["also_in"] = also_in

    if collapsed_count == 0:
        return chat_blocks, 0

    kept_by_block: dict[int, list[dict[str, Any]]] = {}
    for idx, rec in enumerate(records):
        if idx not in dropped_indices:
            kept_by_block.setdefault(rec["block_idx"], []).append(rec["msg"])

    updated_blocks: list[dict[str, Any]] = []
    for block_idx, block in enumerate(chat_blocks):
        msgs = kept_by_block.get(block_idx, [])
        if not msgs:
            continue
        updated = dict(block)
        updated["messages"] = msgs
        updated["count"] = len(msgs)
        updated_blocks.append(updated)

    return updated_blocks, collapsed_count


def serialized_len(obj: Any) -> int:
    """Return the compact JSON character length of an object."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def apply_budget(
    items: list[dict[str, Any]],
    max_chars: int = 24000,
) -> tuple[list[dict[str, Any]], bool, int | None]:
    """Keep items within max_chars serialized JSON budget (always keeping >=1 if non-empty)."""
    if not items:
        return [], False, None

    kept: list[dict[str, Any]] = []
    used = 2  # outer JSON array brackets "[]"

    for idx, item in enumerate(items):
        item_len = serialized_len(item) + (1 if idx > 0 else 0)
        if idx == 0 or (max_chars > 0 and used + item_len <= max_chars):
            kept.append(item)
            used += item_len
        else:
            last_id = kept[-1].get("id")
            return kept, True, int(last_id) if last_id is not None else None

    return kept, False, None


def _render_message_md(msg: dict[str, Any]) -> list[str]:
    """Render a normalized message dictionary as clean Markdown lines."""
    sender = msg.get("sender") or {}
    sender_label = sender.get("name") or (
        f"@{sender['username']}" if sender.get("username") else "unknown"
    )
    if sender.get("username") and sender.get("name"):
        sender_label = f"{sender['name']} (@{sender['username']})"

    badges: list[str] = []
    if msg.get("views") is not None:
        badges.append(f"views:{msg['views']}")
    if msg.get("forwards") is not None:
        badges.append(f"fwd:{msg['forwards']}")
    if msg.get("replies_count") is not None:
        badges.append(f"replies:{msg['replies_count']}")
    reactions = msg.get("reactions") or {}
    if reactions:
        react_str = " ".join(f"{k}:{v}" for k, v in reactions.items())
        badges.append(f"reactions:[{react_str}]")

    msg_id_label = f"[#{msg.get('id')}]({msg['url']})" if msg.get("url") else f"#{msg.get('id')}"
    header = f"### {msg_id_label} | {msg.get('date') or ''} | {sender_label}"
    if badges:
        header += f" | {' · '.join(badges)}"

    lines = [header]
    grouped_ids = msg.get("grouped_msg_ids") or []
    if len(grouped_ids) > 1:
        lines.append(f"> Album: {', '.join(f'#{gid}' for gid in grouped_ids)}")
    if msg.get("noise_flags"):
        lines.append(f"> Noise flags: {', '.join(msg['noise_flags'])}")
    if msg.get("forward_from"):
        lines.append(f"> Forwarded from: {msg['forward_from']}")
    if msg.get("reply_to_msg_id"):
        topic_part = f" (topic #{msg['topic_id']})" if msg.get("topic_id") else ""
        lines.append(f"> Reply to: #{msg['reply_to_msg_id']}{topic_part}")

    text = (msg.get("text") or "").strip()
    if text:
        lines.append(text)
    if msg.get("text_truncated"):
        lines.append("_[message truncated]_")

    media_items = msg.get("media_items")
    if media_items is None:
        media_items = [msg["media"]] if msg.get("media") else []
    for idx, media in enumerate(media_items):
        m_parts = [media.get("kind", "media")]
        if media.get("filename"):
            m_parts.append(str(media["filename"]))
        if media.get("size_bytes") is not None:
            m_parts.append(f"{media['size_bytes']}B")
        if media.get("title"):
            m_parts.append(str(media["title"]))
        if media.get("url"):
            m_parts.append(str(media["url"]))
        prefix = f"Media[{idx + 1}]" if len(media_items) > 1 else "Media"
        lines.append(f"- {prefix}: {' | '.join(m_parts)}")

    links = msg.get("links") or []
    if links:
        lines.append(f"- Links: {', '.join(links)}")

    also_in = msg.get("also_in") or []
    if also_in:
        refs = []
        for entry in also_in:
            label = entry.get("title") or entry.get("username") or str(entry.get("chat_id"))
            if entry.get("url"):
                label = f"[{label}]({entry['url']})"
            if entry.get("views") is not None:
                label += f" ({entry['views']}v)"
            refs.append(label)
        lines.append(f"- Also in: {', '.join(refs)}")

    lines.append("")
    return lines


def _format_markdown(payload: dict[str, Any]) -> str:
    """Format a tg-scout response payload as readable Markdown."""
    kind = payload.get("kind") or payload.get("command")
    lines: list[str] = []

    if kind == "status":
        lines.append("# tg-scout Status")
        lines.append(f"- Authorized: {payload.get('authorized')}")
        lines.append(f"- Proxy: {payload.get('proxy', 'none')}")
        account = payload.get("account") or {}
        if account:
            lines.append(f"- Account ID: {account.get('id')} (premium={account.get('premium')})")
        quotas = payload.get("quotas") or {}
        if quotas:
            lines.append(
                f"- Quotas: folders={quotas.get('folder_limit')}, chats_per_folder={quotas.get('chats_per_folder')}, channels={quotas.get('channel_supergroup_limit')}"
            )
        dialogs = payload.get("dialogs") or {}
        if dialogs:
            lines.append(
                f"- Dialogs: channels={dialogs.get('channel', 0)}, groups={dialogs.get('group', 0)}, blocked_private={dialogs.get('blocked_private', 0)}, blocked_bot={dialogs.get('blocked_bot', 0)}"
            )
        return "\n".join(lines).strip()

    if kind == "folders":
        lines.append(f"# Telegram Folders ({payload.get('count', 0)})")
        lines.append("")
        lines.append("| ID | Title | Allowed Chats | Channels | Groups |")
        lines.append("| --- | --- | ---: | ---: | ---: |")
        for f in payload.get("folders", []):
            lines.append(
                f"| {f.get('id')} | {f.get('title', '')} | {f.get('allowed_chat_count', 0)} | {f.get('channel_count', 0)} | {f.get('group_count', 0)} |"
            )
        return "\n".join(lines).strip()

    if kind == "chats":
        lines.append(f"# Allowed Chats ({payload.get('count', 0)})")
        lines.append("")
        lines.append("| ID | Kind | Title | Username | Forum | Unread | RuleBlocked | Folders |")
        lines.append("| --- | --- | --- | --- | --- | ---: | --- | --- |")
        for c in payload.get("chats", []):
            uname = f"@{c['username']}" if c.get("username") else "-"
            folders = ", ".join(c.get("folder_names") or []) or "-"
            lines.append(
                f"| {c.get('id')} | {c.get('kind')} | {c.get('title', '')} | {uname} | {bool(c.get('is_forum'))} | {c.get('unread_count', 0)} | {bool(c.get('blocked_by_rule'))} | {folders} |"
            )
        return "\n".join(lines).strip()

    if kind == "topics":
        chat = payload.get("chat") or {}
        lines.append(f"# Forum Topics: {chat.get('title', chat.get('id', ''))}")
        if not payload.get("is_forum", True):
            lines.append(f"\n{payload.get('note', 'Chat is not a forum.')}")
            return "\n".join(lines).strip()
        lines.append("")
        lines.append("| Topic ID | Title | Top Msg | Unread | Closed | Pinned |")
        lines.append("| ---: | --- | ---: | ---: | --- | --- |")
        for t in payload.get("topics", []):
            lines.append(
                f"| {t.get('topic_id')} | {t.get('title', '')} | {t.get('top_message', '')} | {t.get('unread_count', 0)} | {bool(t.get('closed'))} | {bool(t.get('pinned'))} |"
            )
        return "\n".join(lines).strip()

    if kind in ("read", "thread"):
        chat = payload.get("chat") or {}
        title = chat.get("title") or chat.get("id") or ""
        header_label = "Thread" if kind == "thread" else "Messages"
        lines.append(f"# {header_label}: {title} (`{chat.get('id')}`)")
        meta = [f"count={payload.get('count', 0)}", f"truncated={bool(payload.get('truncated'))}"]
        if payload.get("next_offset_id") is not None:
            meta.append(f"next_offset_id={payload['next_offset_id']}")
        if payload.get("next_min_id") is not None:
            meta.append(f"next_min_id={payload['next_min_id']}")
        if payload.get("thread_status"):
            meta.append(f"status={payload['thread_status']}")
        if payload.get("cursor"):
            state = f"committed={bool(payload.get('committed'))}"
            if payload.get("staged"):
                state += ", staged=True"
            meta.append(f"cursor={payload['cursor']} ({state})")
        lines.append(f"- {' | '.join(meta)}")
        lines.append("")
        if payload.get("root_message"):
            lines.append("## Root Post")
            lines.extend(_render_message_md(payload["root_message"]))
        if kind == "thread":
            lines.append("## Replies")
        for msg in payload.get("messages", []):
            lines.extend(_render_message_md(msg))
        return "\n".join(lines).strip()

    if kind == "digest":
        lines.append(f"# Folder Digest: {payload.get('folder', '')}")
        meta = [
            f"since={payload.get('since', '')}",
            f"scanned={payload.get('scanned_chats', 0)}",
            f"active={payload.get('active_chats', 0)}",
            f"messages={payload.get('total_messages', 0)}",
            f"truncated={bool(payload.get('truncated'))}",
        ]
        if payload.get("dedup_collapsed"):
            meta.append(f"dedup_collapsed={payload['dedup_collapsed']}")
        if payload.get("skipped_blocked_chats"):
            meta.append(f"skipped_blocked={payload['skipped_blocked_chats']}")
        if payload.get("cursor"):
            state = f"committed={bool(payload.get('committed'))}"
            if payload.get("staged"):
                state += ", staged=True"
            meta.append(f"cursor={payload['cursor']} ({state})")
        lines.append(f"- {' | '.join(meta)}")
        lines.append("")
        for chat_entry in payload.get("chats", []):
            chat = chat_entry.get("chat") or {}
            lines.append(
                f"## {chat.get('title', '')} (`{chat.get('id')}`) — {chat_entry.get('count', 0)} msgs (truncated={bool(chat_entry.get('truncated'))})"
            )
            lines.append("")
            for msg in chat_entry.get("messages", []):
                lines.extend(_render_message_md(msg))
        return "\n".join(lines).strip()

    if kind == "media":
        chat = payload.get("chat") or {}
        lines.append(f"# Media Download: {chat.get('title', chat.get('id', ''))}")
        lines.append(f"- Output dir: `{payload.get('out_dir', '')}`")
        for item in payload.get("files", []):
            lines.append(
                f"- Saved msg #{item.get('message_id')}: `{item.get('path')}` ({item.get('kind')}, {item.get('size_bytes')} bytes, {item.get('mime_type')})"
            )
        for item in payload.get("skipped", []):
            lines.append(f"- Skipped msg #{item.get('message_id')}: {item.get('reason')}")
        return "\n".join(lines).strip()

    if kind == "cursors":
        lines.append("# Cursors")
        if payload.get("action") == "commit":
            lines.append(
                f"- Committed `{payload.get('cursor')}`: {payload.get('committed', 0)} chats updated"
            )
            for chat_id, info in (payload.get("entries") or {}).items():
                lines.append(
                    f"  - `{chat_id}`: last_id={info.get('last_message_id')} date={info.get('last_message_date')}"
                )
            return "\n".join(lines).strip()
        if "deleted" in payload:
            scope = "pending " if payload.get("pending_only") else ""
            lines.append(f"- Reset {scope}`{payload.get('cursor')}`: {payload.get('deleted')} entries removed")
            return "\n".join(lines).strip()
        cursors = payload.get("cursors") or {}
        pending = payload.get("pending") or {}
        if not cursors and not pending:
            lines.append("_No cursors recorded._")
            return "\n".join(lines).strip()
        for name, chats in cursors.items():
            lines.append(f"## {name}")
            for chat_id, info in chats.items():
                lines.append(
                    f"- `{chat_id}`: last_id={info.get('last_message_id')} date={info.get('last_message_date')} updated={info.get('updated_at')}"
                )
        if pending:
            lines.append("## Pending (staged, uncommitted)")
            for name, chats in pending.items():
                for chat_id, info in chats.items():
                    lines.append(
                        f"- `{name}` / `{chat_id}`: pending_id={info.get('last_message_id')} date={info.get('last_message_date')} staged={info.get('staged_at')}"
                    )
        return "\n".join(lines).strip()

    if kind == "rules":
        lines.append("# Rules")
        rules = payload.get("rules") or {}
        lines.append(f"- multi_bot_threshold: {rules.get('multi_bot_threshold', 2)}")
        lines.append(f"- stopwords: {', '.join(rules.get('stopwords') or []) or '(none)'}")
        regex_list = rules.get("regex") or []
        lines.append(
            "- regex: "
            + (", ".join(f"{r.get('name')}=`{r.get('pattern')}`" for r in regex_list) or "(none)")
        )
        lines.append(f"- blocked_chats: {', '.join(str(x) for x in (rules.get('blocked_chats') or [])) or '(none)'}")
        lines.append(
            f"- blocked_senders: {', '.join(str(x) for x in (rules.get('blocked_senders') or [])) or '(none)'}"
        )
        return "\n".join(lines).strip()

    return "```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```"


def format_output(payload: dict[str, Any], fmt: str = "json") -> str:
    """Format a response payload as compact JSON or clean Markdown."""
    normalized = fmt.strip().lower()
    if normalized == "json":
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if normalized == "md":
        return _format_markdown(payload)
    raise ValueError(f"Unsupported format {fmt!r}; expected 'json' or 'md'")
