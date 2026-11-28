from __future__ import annotations

from types import SimpleNamespace

import pytest
from telethon.tl.types import Channel, Chat, User

from tg_scout.guard import (
    ALLOWED_KINDS,
    assert_allowed_entity,
    classify_entity,
    is_allowed_kind,
    resolve_allowed_chat,
)


def _make_channel(entity_id: int = 1001, title: str = "AI News", username: str | None = "ai_news") -> Channel:
    return Channel(
        id=entity_id,
        title=title,
        photo=None,
        date=None,
        broadcast=True,
        megagroup=False,
        username=username,
    )


def _make_megagroup(entity_id: int = 1002, title: str = "AI Builders", username: str | None = "ai_builders") -> Channel:
    return Channel(
        id=entity_id,
        title=title,
        photo=None,
        date=None,
        broadcast=False,
        megagroup=True,
        username=username,
    )


def _make_legacy_group(entity_id: int = 2001, title: str = "Legacy Group") -> Chat:
    return Chat(
        id=entity_id,
        title=title,
        photo=None,
        participants_count=5,
        date=None,
        version=1,
    )


def _make_user(entity_id: int = 3001, *, bot: bool = False, username: str | None = "alice") -> User:
    return User(
        id=entity_id,
        bot=bot,
        first_name="Alice" if not bot else "HelperBot",
        username=username,
    )


def test_allowed_kinds_constant() -> None:
    assert ALLOWED_KINDS == {"channel", "group"}
    assert is_allowed_kind("channel") is True
    assert is_allowed_kind("group") is True
    assert is_allowed_kind("private") is False
    assert is_allowed_kind("bot") is False


def test_classify_entity_real_telethon_types() -> None:
    assert classify_entity(_make_channel()) == "channel"
    assert classify_entity(_make_megagroup()) == "group"
    assert classify_entity(_make_legacy_group()) == "group"
    assert classify_entity(_make_user(bot=False)) == "private"
    assert classify_entity(_make_user(bot=True, username="my_bot")) == "bot"


def test_assert_allowed_entity_blocks_private_and_bot() -> None:
    assert assert_allowed_entity(_make_channel()) == "channel"
    assert assert_allowed_entity(_make_megagroup()) == "group"
    assert assert_allowed_entity(_make_legacy_group()) == "group"

    with pytest.raises(PermissionError):
        assert_allowed_entity(_make_user(bot=False))

    with pytest.raises(PermissionError):
        assert_allowed_entity(_make_user(bot=True, username="helper_bot"))


def _sample_dialogs() -> list[dict]:
    return [
        {
            "id": -1001111111111,
            "entity_id": 1111111111,
            "title": "DeepSeek Tech Channel",
            "username": "deepseek_tech",
            "usernames": ["deepseek_tech", "deepseek_alt"],
            "kind": "channel",
        },
        {
            "id": -1002222222222,
            "entity_id": 2222222222,
            "title": "AI Engineering Group",
            "username": "ai_eng_group",
            "usernames": ["ai_eng_group"],
            "kind": "group",
        },
        {
            "id": -1003333333333,
            "entity_id": 3333333333,
            "title": "AI Research Digest",
            "username": "ai_research_digest",
            "usernames": ["ai_research_digest"],
            "kind": "channel",
        },
        {
            "id": 4444444,
            "entity_id": 4444444,
            "title": "Alice DM",
            "username": "alice_private",
            "usernames": [],
            "kind": "private",
        },
        {
            "id": 5555555,
            "entity_id": 5555555,
            "title": "HelperBot",
            "username": "helper_bot",
            "usernames": [],
            "kind": "bot",
        },
    ]


def test_resolve_allowed_chat_exact_matches() -> None:
    dialogs = _sample_dialogs()

    by_id = resolve_allowed_chat(dialogs, "-1001111111111")
    assert by_id["id"] == -1001111111111

    by_entity_id = resolve_allowed_chat(dialogs, "2222222222")
    assert by_entity_id["id"] == -1002222222222

    by_at_username = resolve_allowed_chat(dialogs, "@DeepSeek_Tech")
    assert by_at_username["id"] == -1001111111111

    by_collectible = resolve_allowed_chat(dialogs, "deepseek_alt")
    assert by_collectible["id"] == -1001111111111

    by_exact_title = resolve_allowed_chat(dialogs, "ai engineering group")
    assert by_exact_title["id"] == -1002222222222


def test_resolve_allowed_chat_fuzzy_unique_and_ambiguous() -> None:
    dialogs = _sample_dialogs()

    unique = resolve_allowed_chat(dialogs, "DeepSeek")
    assert unique["id"] == -1001111111111

    with pytest.raises(ValueError) as exc_info:
        resolve_allowed_chat(dialogs, "AI ")
    msg = str(exc_info.value)
    assert "AI Engineering Group" in msg
    assert "AI Research Digest" in msg


def test_resolve_allowed_chat_blocks_private_and_bot_and_unknown() -> None:
    dialogs = _sample_dialogs()

    with pytest.raises(PermissionError):
        resolve_allowed_chat(dialogs, "@alice_private")

    with pytest.raises(PermissionError):
        resolve_allowed_chat(dialogs, "5555555")

    with pytest.raises(PermissionError):
        resolve_allowed_chat(dialogs, "HelperBot")

    with pytest.raises(LookupError):
        resolve_allowed_chat(dialogs, "@nonexistent_external_channel")
