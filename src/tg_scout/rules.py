"""Local noise-filtering rules store and non-destructive spam detection."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

DEFAULT_MULTI_BOT_THRESHOLD = 2

_NUMERIC_ID_RE = re.compile(r"^[+-]?\d+$")
_BOT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]+bot)\b", re.IGNORECASE)
_SEPARATOR_OBFUSCATION_RE = re.compile(
    r"(?<=[^\W_])(?:\s*[/\\\.·•・\-_*|~、,+]+\s*)(?=[^\W_])"
)
_CJK_SPACE_OBFUSCATION_RE = re.compile(
    r"(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])\s+"
    r"(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
)


def default_rules() -> dict[str, Any]:
    """Return a fresh copy of the default rules schema."""
    return {
        "stopwords": [],
        "regex": [],
        "blocked_chats": [],
        "blocked_senders": [],
        "multi_bot_threshold": DEFAULT_MULTI_BOT_THRESHOLD,
    }


def _strip_invisible(text: str) -> str:
    return "".join(
        ch for ch in text if unicodedata.category(ch) != "Cf" and ch != "\u00ad"
    )


def normalize_for_spam(text: str) -> str:
    """Normalize text for obfuscated spam matching (NFKC, zero-width, separators)."""
    if not text:
        return ""
    cleaned = _strip_invisible(unicodedata.normalize("NFKC", str(text))).casefold()
    cleaned = _SEPARATOR_OBFUSCATION_RE.sub("", cleaned)
    cleaned = _CJK_SPACE_OBFUSCATION_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _normalize_rules_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Rules file must contain a JSON object")

    base = default_rules()

    stopwords = raw.get("stopwords", [])
    if not isinstance(stopwords, list):
        raise ValueError("rules.stopwords must be a list")
    base["stopwords"] = [str(w).strip() for w in stopwords if str(w).strip()]

    regex_list = raw.get("regex", [])
    if not isinstance(regex_list, list):
        raise ValueError("rules.regex must be a list")
    normalized_regex: list[dict[str, str]] = []
    for item in regex_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        pattern = item.get("pattern")
        if name and isinstance(pattern, str) and pattern:
            normalized_regex.append({"name": name, "pattern": pattern})
    base["regex"] = normalized_regex

    blocked_chats = raw.get("blocked_chats", [])
    if not isinstance(blocked_chats, list):
        raise ValueError("rules.blocked_chats must be a list")
    base["blocked_chats"] = [str(c).strip() for c in blocked_chats if str(c).strip()]

    blocked_senders = raw.get("blocked_senders", [])
    if not isinstance(blocked_senders, list):
        raise ValueError("rules.blocked_senders must be a list")
    base["blocked_senders"] = [
        str(s).strip() for s in blocked_senders if str(s).strip()
    ]

    threshold = raw.get("multi_bot_threshold", DEFAULT_MULTI_BOT_THRESHOLD)
    if isinstance(threshold, bool) or (
        isinstance(threshold, float) and not threshold.is_integer()
    ):
        raise ValueError("rules.multi_bot_threshold must be an integer")
    try:
        base["multi_bot_threshold"] = int(threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError("rules.multi_bot_threshold must be an integer") from exc

    return base


class RulesStore:
    """Atomic JSON store for local noise-filtering and block rules."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        """Load rules from disk, returning defaults if the file does not exist."""
        if not self.path.exists():
            return default_rules()
        raw_text = self.path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return default_rules()
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in rules file: {self.path}") from exc
        return _normalize_rules_payload(data)

    def show(self) -> dict[str, Any]:
        """Return the current rules dictionary."""
        return self.load()

    def _save(self, data: dict[str, Any]) -> None:
        normalized = _normalize_rules_payload(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)

    def add_stopword(self, word: str) -> bool:
        """Add a stopword rule. Returns True if added, False if already present."""
        cleaned = str(word).strip()
        norm_target = normalize_for_spam(cleaned)
        if not norm_target:
            raise ValueError("Stopword must not be empty")
        data = self.load()
        if any(normalize_for_spam(item) == norm_target for item in data["stopwords"]):
            return False
        data["stopwords"].append(cleaned)
        self._save(data)
        return True

    def rm_stopword(self, word: str) -> bool:
        """Remove a stopword rule. Returns True if removed."""
        norm_target = normalize_for_spam(str(word))
        if not norm_target:
            raise ValueError("Stopword must not be empty")
        data = self.load()
        kept = [
            item for item in data["stopwords"]
            if normalize_for_spam(item) != norm_target
        ]
        if len(kept) == len(data["stopwords"]):
            return False
        data["stopwords"] = kept
        self._save(data)
        return True

    def add_regex(self, name: str, pattern: str) -> bool:
        """Validate and add/update a named regex rule."""
        cleaned_name = str(name).strip()
        if not cleaned_name:
            raise ValueError("Regex rule name must not be empty")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("Regex pattern must not be empty")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern for {cleaned_name!r}: {exc}") from exc

        data = self.load()
        for entry in data["regex"]:
            if entry["name"] == cleaned_name:
                if entry["pattern"] == pattern:
                    return False
                entry["pattern"] = pattern
                self._save(data)
                return True

        data["regex"].append({"name": cleaned_name, "pattern": pattern})
        self._save(data)
        return True

    def rm_regex(self, name: str) -> bool:
        """Remove a named regex rule. Returns True if removed."""
        cleaned_name = str(name).strip()
        if not cleaned_name:
            return False
        data = self.load()
        kept = [entry for entry in data["regex"] if entry["name"] != cleaned_name]
        if len(kept) == len(data["regex"]):
            return False
        data["regex"] = kept
        self._save(data)
        return True

    def block_chat(self, ref: str) -> bool:
        """Block a chat reference (id, @username, or title) in digests."""
        cleaned = str(ref).strip()
        if not cleaned:
            raise ValueError("Chat reference must not be empty")
        data = self.load()
        norm_target = cleaned.casefold()
        if any(item.casefold() == norm_target for item in data["blocked_chats"]):
            return False
        data["blocked_chats"].append(cleaned)
        self._save(data)
        return True

    def unblock_chat(self, ref: str) -> bool:
        """Remove a chat reference from blocked_chats. Returns True if removed."""
        cleaned = str(ref).strip()
        if not cleaned:
            return False
        data = self.load()
        norm_target = cleaned.casefold()
        kept = [item for item in data["blocked_chats"] if item.casefold() != norm_target]
        if len(kept) == len(data["blocked_chats"]):
            return False
        data["blocked_chats"] = kept
        self._save(data)
        return True

    def block_sender(self, ref: str) -> bool:
        """Flag messages from a sender username, display name, or numeric id."""
        cleaned = str(ref).strip()
        if not cleaned:
            raise ValueError("Sender reference must not be empty")
        data = self.load()
        norm_target = cleaned.lstrip("@").casefold()
        if any(
            item.lstrip("@").casefold() == norm_target
            for item in data["blocked_senders"]
        ):
            return False
        data["blocked_senders"].append(cleaned)
        self._save(data)
        return True

    def unblock_sender(self, ref: str) -> bool:
        """Remove a sender reference from blocked_senders. Returns True if removed."""
        cleaned = str(ref).strip()
        if not cleaned:
            return False
        data = self.load()
        norm_target = cleaned.lstrip("@").casefold()
        kept = [
            item
            for item in data["blocked_senders"]
            if item.lstrip("@").casefold() != norm_target
        ]
        if len(kept) == len(data["blocked_senders"]):
            return False
        data["blocked_senders"] = kept
        self._save(data)
        return True

    def reset(self) -> int:
        """Clear all custom rules and restore defaults. Returns count of cleared rules."""
        data = self.load()
        removed = (
            len(data["stopwords"])
            + len(data["regex"])
            + len(data["blocked_chats"])
            + len(data["blocked_senders"])
        )
        fresh = default_rules()
        if removed > 0 or data["multi_bot_threshold"] != DEFAULT_MULTI_BOT_THRESHOLD:
            self._save(fresh)
        return removed


def _has_real_media(msg: dict[str, Any]) -> bool:
    media = msg.get("media")
    if isinstance(media, dict) and media.get("kind") not in (None, "", "none"):
        return True
    for item in msg.get("media_items") or ():
        if isinstance(item, dict) and item.get("kind") not in (None, "", "none"):
            return True
    return False


def _sender_matches(sender: Any, blocked_senders: list[str]) -> bool:
    if not isinstance(sender, dict) or not blocked_senders:
        return False

    sender_username = str(sender.get("username") or "").strip().lstrip("@").casefold()
    sender_name = str(sender.get("name") or "").strip().casefold()
    sender_id = sender.get("id")
    sender_id_str = (
        str(sender_id).strip()
        if sender_id is not None and not isinstance(sender_id, bool)
        else ""
    )

    for ref in blocked_senders:
        cleaned = str(ref).strip()
        if not cleaned:
            continue
        if sender_id_str and _NUMERIC_ID_RE.match(cleaned):
            try:
                if int(cleaned) == int(sender_id_str):
                    return True
            except ValueError:
                pass
        if sender_username and cleaned.lstrip("@").casefold() == sender_username:
            return True
        if sender_name and cleaned.casefold() == sender_name:
            return True
    return False


def detect_noise_flags(
    msg: dict[str, Any], rules: dict[str, Any] | None = None
) -> list[str]:
    """Return non-destructive noise flags for a normalized message dict."""
    active_rules = (
        _normalize_rules_payload(rules) if rules is not None else default_rules()
    )
    flags: list[str] = []

    if _sender_matches(msg.get("sender"), active_rules["blocked_senders"]):
        flags.append("blocked_sender")

    raw_text = str(msg.get("text") or "")
    stripped_text = raw_text.strip()
    links = msg.get("links") or []
    if not stripped_text and not links and not _has_real_media(msg):
        flags.append("empty_message")

    nfkc_text = _strip_invisible(unicodedata.normalize("NFKC", raw_text))
    nfkc_lower = nfkc_text.casefold()
    norm_text = normalize_for_spam(raw_text)

    threshold = active_rules["multi_bot_threshold"]
    if threshold > 0 and stripped_text:
        bot_mentions = {m.casefold() for m in _BOT_MENTION_RE.findall(nfkc_text)}
        if len(bot_mentions) >= threshold:
            flags.append("multi_bot_mention")

    matched_stopwords: set[str] = set()
    for word in active_rules["stopwords"]:
        raw_word = _strip_invisible(unicodedata.normalize("NFKC", word)).casefold().strip()
        norm_word = normalize_for_spam(word)
        if norm_word in matched_stopwords:
            continue
        if (raw_word and raw_word in nfkc_lower) or (
            norm_word and norm_word in norm_text
        ):
            flags.append(f"stopword:{word}")
            matched_stopwords.add(norm_word)

    for rule in active_rules["regex"]:
        name = rule["name"]
        pattern = rule["pattern"]
        try:
            compiled = re.compile(pattern)
        except re.error:
            continue
        if compiled.search(raw_text) or compiled.search(nfkc_text) or compiled.search(norm_text):
            flag = f"regex:{name}"
            if flag not in flags:
                flags.append(flag)

    return flags


def is_chat_blocked(chat_record: dict[str, Any], rules: dict[str, Any]) -> bool:
    """Return True if chat_record matches any entry in rules['blocked_chats']."""
    blocked = (rules or {}).get("blocked_chats") or []
    if not blocked:
        return False

    chat_ids: set[int] = set()
    for key in ("id", "entity_id"):
        val = chat_record.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                chat_ids.add(int(val))
            except (TypeError, ValueError):
                pass

    usernames: set[str] = set()
    primary_uname = str(chat_record.get("username") or "").strip().lstrip("@").casefold()
    if primary_uname:
        usernames.add(primary_uname)
    for item in chat_record.get("usernames") or ():
        if isinstance(item, str):
            norm = item.strip().lstrip("@").casefold()
        else:
            if getattr(item, "active", True) is False:
                continue
            norm = str(getattr(item, "username", "") or "").strip().lstrip("@").casefold()
        if norm:
            usernames.add(norm)

    title = str(chat_record.get("title") or "").strip().casefold()

    for ref in blocked:
        cleaned = str(ref).strip()
        if not cleaned:
            continue
        if _NUMERIC_ID_RE.match(cleaned):
            try:
                if int(cleaned) in chat_ids:
                    return True
            except ValueError:
                pass
        uname = cleaned.lstrip("@").casefold()
        if uname and uname in usernames:
            return True
        if title and cleaned.casefold() == title:
            return True
    return False
