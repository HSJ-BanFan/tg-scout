from __future__ import annotations

import json
from pathlib import Path

import pytest

from tg_scout.rules import (
    RulesStore,
    detect_noise_flags,
    is_chat_blocked,
    normalize_for_spam,
)


@pytest.mark.parametrize("value", [1.9, 0.9, -1.9, True, False])
def test_rules_reject_non_integer_threshold(tmp_path: Path, value: object) -> None:
    path = tmp_path / "rules.json"
    content = json.dumps({"multi_bot_threshold": value})
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match="rules.multi_bot_threshold must be an integer"):
        RulesStore(path).load()
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("value, expected", [(2, 2), ("2", 2), (2.0, 2), (0, 0), (-1, -1)])
def test_rules_preserve_integer_threshold(tmp_path: Path, value: object, expected: int) -> None:
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"multi_bot_threshold": value}), encoding="utf-8")

    loaded = RulesStore(path).load()
    assert loaded["multi_bot_threshold"] == expected
    assert type(loaded["multi_bot_threshold"]) is int


def test_rules_store_crud_and_regex_validation(tmp_path: Path) -> None:
    rules_path = tmp_path / "rules.json"
    store = RulesStore(rules_path)

    initial = store.load()
    assert initial["stopwords"] == []
    assert initial["regex"] == []
    assert initial["blocked_chats"] == []
    assert initial["blocked_senders"] == []
    assert initial["multi_bot_threshold"] == 2

    assert store.add_stopword("博彩") is True
    assert store.add_stopword("博彩") is False
    assert store.add_regex("promo", r"https?://spam\.example/\w+") is True
    assert store.add_regex("promo", r"https?://spam\.example/\w+") is False
    assert store.add_regex("promo", r"https?://spam2\.example/\w+") is True
    with pytest.raises(ValueError):
        store.add_regex("broken", r"[unclosed(")

    assert store.block_chat("@spam_chan") is True
    assert store.block_chat("@SPAM_CHAN") is False
    assert store.block_sender("@shady_user") is True
    assert store.block_sender("shady_user") is False

    reloaded = RulesStore(rules_path).show()
    assert reloaded["stopwords"] == ["博彩"]
    assert reloaded["regex"] == [{"name": "promo", "pattern": r"https?://spam2\.example/\w+"}]
    assert reloaded["blocked_chats"] == ["@spam_chan"]
    assert reloaded["blocked_senders"] == ["@shady_user"]

    assert store.rm_stopword("博彩") is True
    assert store.rm_regex("promo") is True
    assert store.unblock_chat("@spam_chan") is True
    assert store.unblock_sender("@shady_user") is True
    assert store.show()["stopwords"] == []

    store.add_stopword("ads")
    store.block_chat("-100999")
    assert store.reset() == 2
    assert store.show()["stopwords"] == []
    assert store.show()["blocked_chats"] == []


def test_normalize_for_spam_nfkc_zero_width_and_separators() -> None:
    assert normalize_for_spam("水/果/機/專/賣/店") == "水果機專賣店"
    assert normalize_for_spam("最.新·18") == "最新18"
    assert normalize_for_spam("水\u200b果\u00ad 机 １８") == "水果机 18"
    assert normalize_for_spam("水 果 机") == "水果机"
    assert normalize_for_spam("A•B・C") == "abc"


def test_detect_noise_flags_all_signals() -> None:
    rules = {
        "stopwords": ["水果机专卖"],
        "regex": [{"name": "tg_invite_spam", "pattern": r"免费领.*福利"}],
        "blocked_chats": [],
        "blocked_senders": ["@spam_sender", "999001"],
        "multi_bot_threshold": 2,
    }

    flagged = detect_noise_flags(
        {
            "sender": {"id": 123, "username": "spam_sender", "name": "Spammer"},
            "text": "水/果/机/专/卖 免费领100元福利 @alpha_bot @beta_bot",
            "links": [],
            "media": None,
            "media_items": [],
        },
        rules,
    )
    assert "blocked_sender" in flagged
    assert "multi_bot_mention" in flagged
    assert "stopword:水果机专卖" in flagged
    assert "regex:tg_invite_spam" in flagged

    # Empty message flagged only when text, links, and media are all empty
    assert detect_noise_flags({"sender": {}, "text": "  ", "links": [], "media": None}, rules) == [
        "empty_message"
    ]
    assert (
        detect_noise_flags(
            {"sender": {}, "text": "", "links": [], "media": {"kind": "photo"}},
            rules,
        )
        == []
    )
    # Single bot mention below threshold is NOT flagged
    assert (
        detect_noise_flags(
            {"sender": {}, "text": "Ask @only_one_bot for help", "links": [], "media": None},
            rules,
        )
        == []
    )


def test_is_chat_blocked_matches_id_username_and_title() -> None:
    rules = {"blocked_chats": ["-100555", "@ad_channel", "Noisy Group"]}
    assert is_chat_blocked({"id": -100555, "entity_id": 555, "title": "X"}, rules) is True
    assert is_chat_blocked({"id": -1001, "entity_id": 1, "username": "AD_Channel", "title": "X"}, rules) is True
    assert is_chat_blocked({"id": -1002, "entity_id": 2, "title": "noisy group"}, rules) is True
    assert is_chat_blocked({"id": -1003, "entity_id": 3, "username": "clean", "title": "Clean"}, rules) is False
