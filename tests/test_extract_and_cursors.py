from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    DocumentAttributeFilename,
    MessageEntityTextUrl,
    MessageEntityUrl,
    ReactionEmoji,
)

from tg_scout.cursors import CursorStore
from tg_scout.extract import (
    apply_budget,
    build_message_url,
    dedup_digest_chats,
    extract_links,
    extract_media_summary,
    extract_reactions,
    format_output,
    merge_grouped_messages,
    normalize_message,
    parse_since,
)


def test_parse_since_relative_and_iso() -> None:
    now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_since("30m", now=now) == now - timedelta(minutes=30)
    assert parse_since("24h", now=now) == now - timedelta(hours=24)
    assert parse_since("7d", now=now) == now - timedelta(days=7)
    assert parse_since("2w", now=now) == now - timedelta(weeks=2)

    iso_dt = parse_since("2026-11-20T08:30:00+08:00", now=now)
    assert iso_dt.utcoffset() == timedelta(hours=8)
    assert iso_dt.year == 2026 and iso_dt.day == 20

    iso_date = parse_since("2026-11-20", now=now)
    assert iso_date.tzinfo is not None
    assert iso_date.year == 2026 and iso_date.month == 11 and iso_date.day == 20

    with pytest.raises(ValueError):
        parse_since("invalid-duration", now=now)


def test_extract_links_dedupes_preserving_order() -> None:
    text = "Check https://example.com/a and https://example.com/b then click link"
    entities = [
        MessageEntityUrl(offset=6, length=21),
        MessageEntityUrl(offset=32, length=21),
        MessageEntityTextUrl(offset=65, length=4, url="https://example.com/a"),
        MessageEntityTextUrl(offset=65, length=4, url="https://openai.com"),
    ]
    media = SimpleNamespace(webpage=SimpleNamespace(url="https://anthropic.com", title="Anthropic"))
    msg = SimpleNamespace(raw_text=text, message=text, entities=entities, media=media)

    assert extract_links(msg) == [
        "https://example.com/a",
        "https://example.com/b",
        "https://openai.com",
        "https://anthropic.com",
    ]


def test_extract_media_summary_variants() -> None:
    photo_msg = SimpleNamespace(
        media=SimpleNamespace(photo=SimpleNamespace(sizes=[])),
        file=None,
    )
    assert extract_media_summary(photo_msg)["kind"] == "photo"

    doc = SimpleNamespace(
        size=102400,
        mime_type="application/pdf",
        attributes=[DocumentAttributeFilename(file_name="report.pdf")],
    )
    doc_msg = SimpleNamespace(
        photo=None,
        video=None,
        audio=None,
        voice=None,
        sticker=None,
        document=doc,
        media=SimpleNamespace(document=doc),
        file=SimpleNamespace(name="report.pdf", mime_type="application/pdf", size=102400),
    )
    summary = extract_media_summary(doc_msg)
    assert summary["kind"] == "document"
    assert summary["filename"] == "report.pdf"
    assert summary["mime_type"] == "application/pdf"
    assert summary["size_bytes"] == 102400

    web_msg = SimpleNamespace(
        photo=None,
        video=None,
        audio=None,
        voice=None,
        sticker=None,
        document=None,
        media=SimpleNamespace(webpage=SimpleNamespace(url="https://example.com", title="Example")),
        file=None,
    )
    web_summary = extract_media_summary(web_msg)
    assert web_summary["kind"] == "webpage"
    assert web_summary["url"] == "https://example.com"


def test_extract_reactions_and_normalize_message() -> None:
    msg = SimpleNamespace(
        id=42,
        date=datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc),
        raw_text="Hello world " + ("x" * 100),
        message="Hello world " + ("x" * 100),
        entities=[],
        media=None,
        photo=None,
        video=None,
        audio=None,
        voice=None,
        sticker=None,
        document=None,
        file=None,
        sender=SimpleNamespace(first_name="Bob", last_name="Builder", title=None, username="bob", bot=False),
        reply_to=SimpleNamespace(reply_to_msg_id=10, reply_to_top_id=5, forum_topic=True),
        forward=SimpleNamespace(from_name="Forwarded Channel", chat=SimpleNamespace(title="Source Channel")),
        views=1250,
        forwards=33,
        replies=SimpleNamespace(replies=7),
        reactions=SimpleNamespace(
            results=[
                SimpleNamespace(reaction=ReactionEmoji(emoticon="👍"), count=12),
                SimpleNamespace(reaction=ReactionEmoji(emoticon="🔥"), count=4),
            ]
        ),
        action=None,
    )

    assert extract_reactions(msg) == {"👍": 12, "🔥": 4}
    norm = normalize_message(msg, chat_id=-10012345, max_message_chars=40)
    assert norm["id"] == 42
    assert norm["chat_id"] == -10012345
    assert norm["text_truncated"] is True
    assert len(norm["text"]) <= 45  # allows short ellipsis marker if added
    assert norm["sender"]["username"] == "bob"
    assert norm["sender"]["is_bot"] is False
    assert norm["reply_to_msg_id"] == 10
    assert norm["topic_id"] == 5
    assert norm["views"] == 1250
    assert norm["forwards"] == 33
    assert norm["replies_count"] == 7
    assert norm["reactions"] == {"👍": 12, "🔥": 4}
    assert norm["forward_from"]


def test_apply_budget_truncation_and_min_one_item() -> None:
    items = [
        {"id": 100, "text": "A" * 200},
        {"id": 99, "text": "B" * 200},
        {"id": 98, "text": "C" * 200},
    ]
    kept, truncated, next_offset = apply_budget(items, max_chars=450)
    assert len(kept) == 2
    assert truncated is True
    assert next_offset == 99

    # Even if first item exceeds max_chars, at least 1 item must be kept
    kept_one, truncated_one, next_one = apply_budget(items, max_chars=50)
    assert len(kept_one) == 1
    assert truncated_one is True
    assert next_one == 100


def test_format_output_json_and_md() -> None:
    payload = {
        "command": "read",
        "chat": {"id": -100123, "title": "Tech Channel", "username": "tech", "kind": "channel"},
        "messages": [
            {
                "id": 77,
                "date": "2026-11-28T18:00:00+08:00",
                "chat_id": -100123,
                "sender": {"name": "Tech Channel", "username": "tech", "is_bot": False},
                "text": "New release out now",
                "text_truncated": False,
                "links": ["https://example.com"],
                "reply_to_msg_id": None,
                "topic_id": None,
                "forward_from": None,
                "views": 500,
                "forwards": 10,
                "replies_count": 3,
                "reactions": {"🔥": 8},
                "media": None,
            }
        ],
        "truncated": False,
        "has_more": False,
        "next_offset_id": None,
    }
    as_json = format_output(payload, "json")
    parsed = json.loads(as_json)
    assert parsed["messages"][0]["id"] == 77

    as_md = format_output(payload, "md")
    assert "Tech Channel" in as_md
    assert "New release out now" in as_md


def test_cursor_store_non_destructive_commit_and_reset(tmp_path: Path) -> None:
    cursor_file = tmp_path / "cursors.json"
    store = CursorStore(cursor_file)

    assert store.get("interest-radar", -100123) is None
    assert store.list_all() == {}

    store.set("interest-radar", -100123, 500, "2026-11-28T20:00:00+08:00")
    store.set("interest-radar", -100456, 900, "2026-11-28T21:00:00+08:00")
    store.set("other-bot", -100123, 120, None)

    reloaded = CursorStore(cursor_file)
    entry = reloaded.get("interest-radar", -100123)
    assert entry is not None
    assert entry["last_message_id"] == 500
    assert entry["last_message_date"] == "2026-11-28T20:00:00+08:00"
    assert "updated_at" in entry

    # Reset single chat
    removed_one = reloaded.reset("interest-radar", -100123)
    assert removed_one == 1
    assert reloaded.get("interest-radar", -100123) is None
    assert reloaded.get("interest-radar", -100456) is not None

    # Reset entire cursor name
    removed_rest = reloaded.reset("interest-radar")
    assert removed_rest == 1
    assert "interest-radar" not in reloaded.list_all()
    assert reloaded.get("other-bot", -100123)["last_message_id"] == 120


def test_sanitize_filename_prevents_traversal_and_reserved_names() -> None:
    from tg_scout.reader import sanitize_filename

    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename(r"C:\Windows\System32\..\evil:name?.txt") == "evil_name_.txt"
    assert sanitize_filename("CON.txt").startswith("_")
    assert sanitize_filename("") == "file"


def test_dialog_filter_matching_rules() -> None:
    from telethon import utils
    from telethon.tl import types
    from tg_scout.reader import _dialog_matches_filter

    ch_id = utils.get_peer_id(types.PeerChannel(1001))
    grp_id = utils.get_peer_id(types.PeerChannel(2002))
    bot_id = utils.get_peer_id(types.PeerUser(3003))

    ch_dialog = SimpleNamespace(id=ch_id, archived=False, unread_count=2, dialog=None)
    grp_dialog = SimpleNamespace(id=grp_id, archived=True, unread_count=0, dialog=None)
    bot_dialog = SimpleNamespace(id=bot_id, archived=False, unread_count=1, dialog=None)

    flt = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="Tech", entities=[]),
        pinned_peers=[],
        include_peers=[],
        exclude_peers=[types.InputPeerChannel(channel_id=2002, access_hash=0)],
        broadcasts=True,
        groups=True,
        bots=True,
        exclude_archived=True,
    )
    assert _dialog_matches_filter(ch_dialog, flt, "channel") is True
    assert _dialog_matches_filter(grp_dialog, flt, "group") is False
    # DialogFilterChatlist ignores boolean flags and matches only include/pinned peers
    chatlist = types.DialogFilterChatlist(
        id=3,
        title=types.TextWithEntities(text="Shared", entities=[]),
        pinned_peers=[],
        include_peers=[types.InputPeerChannel(channel_id=1001, access_hash=0)],
    )
    assert _dialog_matches_filter(ch_dialog, chatlist, "channel") is True
    assert _dialog_matches_filter(bot_dialog, chatlist, "bot") is False

    default_flt = types.DialogFilterDefault()
    assert _dialog_matches_filter(ch_dialog, default_flt, "channel") is True
    assert _dialog_matches_filter(grp_dialog, default_flt, "group") is True


def test_read_messages_cursor_non_destructive_and_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from telethon.tl.types import Channel
    from tg_scout import reader
    from tg_scout.config import AppPaths

    paths = AppPaths(
        config_path=tmp_path / "cfg.json",
        session_path=tmp_path / "sess.session",
        state_dir=tmp_path / "state",
        lock_path=tmp_path / "state" / "account.lock",
        cursors_path=tmp_path / "state" / "cursors.json",
    )
    chan = Channel(id=111, title="AI Feed", photo=None, date=None, broadcast=True, megagroup=False, username="ai_feed")
    dlg = SimpleNamespace(id=-1000000000111, title="AI Feed", entity=chan, input_entity=chan, archived=False, unread_count=0, pinned=False)
    msgs = [
        SimpleNamespace(
            id=11,
            date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            raw_text="msg 11",
            entities=[],
            media=None,
            sender=None,
            views=10,
            forwards=1,
            replies=None,
            reactions=None,
            reply_to=None,
            fwd_from=None,
            action=None,
        ),
        SimpleNamespace(
            id=12,
            date=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),
            raw_text="msg 12",
            entities=[],
            media=None,
            sender=None,
            views=20,
            forwards=2,
            replies=None,
            reactions=None,
            reply_to=None,
            fwd_from=None,
            action=None,
        ),
    ]

    class FakeClient:
        async def __call__(self, req):
            return SimpleNamespace(filters=[])

        async def iter_dialogs(self, limit=None):
            yield dlg

        async def iter_messages(self, entity, **kwargs):
            min_id = kwargs.get("min_id") or 0
            seq = msgs if kwargs.get("reverse") else list(reversed(msgs))
            for m in seq:
                if m.id > min_id:
                    yield m

    @asynccontextmanager
    async def fake_open_client(_paths=None):
        yield FakeClient()

    monkeypatch.setattr(reader, "open_client", fake_open_client)

    store = CursorStore(paths.cursors_path)
    store.set("radar", -1000000000111, 10, None)

    res_dry = asyncio.run(reader.read_messages("@ai_feed", cursor="radar", commit=False, paths=paths))
    assert res_dry["reverse"] is True
    assert res_dry["committed"] is False
    assert [m["id"] for m in res_dry["messages"]] == [11, 12]
    assert store.get("radar", -1000000000111)["last_message_id"] == 10

    res_commit = asyncio.run(reader.read_messages("@ai_feed", cursor="radar", commit=True, paths=paths))
    assert res_commit["committed"] is True
    assert store.get("radar", -1000000000111)["last_message_id"] == 12

    # Truncated newest-first sets next_offset_id; truncated cursor oldest-first sets next_min_id
    res_newest_limit = asyncio.run(reader.read_messages("@ai_feed", limit=1, paths=paths))
    assert res_newest_limit["truncated"] is True
    assert res_newest_limit["next_offset_id"] == 12
    assert res_newest_limit["next_min_id"] is None

    store.set("radar2", -1000000000111, 10, None)
    res_cursor_limit = asyncio.run(reader.read_messages("@ai_feed", cursor="radar2", limit=1, commit=False, paths=paths))
    assert res_cursor_limit["truncated"] is True
    assert res_cursor_limit["next_min_id"] == 11
    assert res_cursor_limit["next_offset_id"] is None


def test_read_thread_missing_discussion_and_media_size_none(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from telethon import errors
    from telethon.tl.types import Channel
    from tg_scout import reader
    from tg_scout.config import AppPaths

    paths = AppPaths(
        config_path=tmp_path / "cfg.json",
        session_path=tmp_path / "sess.session",
        state_dir=tmp_path / "state",
        lock_path=tmp_path / "state" / "account.lock",
        cursors_path=tmp_path / "state" / "cursors.json",
    )
    chan = Channel(id=222, title="NoComments", photo=None, date=None, broadcast=True, megagroup=False, username="nocomments")
    dlg = SimpleNamespace(id=-1000000000222, title="NoComments", entity=chan, input_entity=chan, archived=False, unread_count=0, pinned=False)
    root_msg = SimpleNamespace(
        id=55,
        date=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),
        raw_text="Post",
        entities=[],
        media=SimpleNamespace(photo=SimpleNamespace(sizes=[])),
        file=SimpleNamespace(size=None, name="../bad:file.jpg", ext=".jpg", mime_type="image/jpeg"),
        sender=None,
        views=5,
        forwards=0,
        replies=None,
        reactions=None,
        reply_to=None,
        fwd_from=None,
        action=None,
    )

    class FakeClient:
        async def __call__(self, req):
            raise errors.MsgIdInvalidError(request=None)

        async def iter_dialogs(self, limit=None):
            yield dlg

        async def get_messages(self, entity, ids=None):
            return root_msg

        async def download_media(self, msg, file=None):
            Path(file).write_bytes(b"12345")
            return file

    @asynccontextmanager
    async def fake_open_client(_paths=None):
        yield FakeClient()

    monkeypatch.setattr(reader, "open_client", fake_open_client)

    thread_res = asyncio.run(reader.read_thread("@nocomments", 55, paths=paths))
    assert thread_res["messages"] == []
    assert "MsgIdInvalidError" in thread_res["thread_status"]

    media_res = asyncio.run(reader.download_media("@nocomments", [55], out_dir=tmp_path / "dl", max_size_mb=1, paths=paths))
    assert len(media_res["files"]) == 1
    saved = Path(media_res["files"][0]["path"])
    assert saved.parent == tmp_path / "dl"
    assert saved.name.endswith("_bad_file.jpg")


def test_dialogs_cache_short_ttl_and_midstream_auth_key_conflict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from telethon import errors
    from telethon.tl.types import Channel
    from tg_scout import reader
    from tg_scout.config import AppPaths
    from tg_scout.session import SessionConflictError

    sess_path = tmp_path / "sess.session"
    sess_path.write_bytes(b"sqlite-placeholder")
    paths = AppPaths(
        config_path=tmp_path / "cfg.json",
        session_path=sess_path,
        state_dir=tmp_path / "state",
        lock_path=tmp_path / "state" / "account.lock",
        cursors_path=tmp_path / "state" / "cursors.json",
    )
    chan = Channel(id=333, title="CachedChan", photo=None, date=None, broadcast=True, megagroup=False, username="cached_chan")
    dlg = SimpleNamespace(id=-1000000000333, title="CachedChan", entity=chan, input_entity=chan, archived=False, unread_count=0, pinned=False)
    msg = SimpleNamespace(
        id=1,
        date=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),
        raw_text="ok",
        entities=[],
        media=None,
        sender=None,
        views=1,
        forwards=0,
        replies=None,
        reactions=None,
        reply_to=None,
        fwd_from=None,
        action=None,
    )
    counters = {"iter_dialogs": 0, "fail_get_input": False, "raise_dup": False}

    class FakeClient:
        async def iter_dialogs(self, limit=None):
            counters["iter_dialogs"] += 1
            yield dlg

        async def get_input_entity(self, ref):
            if counters["fail_get_input"]:
                raise ValueError("not in MemorySession")
            return chan

        async def get_entity(self, ref):
            return chan

        async def iter_messages(self, entity, **kwargs):
            if counters["raise_dup"]:
                raise errors.AuthKeyDuplicatedError(request=None)
            yield msg

    @asynccontextmanager
    async def fake_open_client(_paths=None):
        yield FakeClient()

    monkeypatch.setattr(reader, "open_client", fake_open_client)

    # First call populates dialogs_cache.json via iter_dialogs
    res1 = asyncio.run(reader.read_messages("@cached_chan", paths=paths))
    assert res1["count"] == 1
    assert counters["iter_dialogs"] == 1
    assert (paths.state_dir / "dialogs_cache.json").exists()

    # Second call hits cache and uses get_input_entity without calling iter_dialogs
    res2 = asyncio.run(reader.read_messages("@cached_chan", paths=paths))
    assert res2["count"] == 1
    assert counters["iter_dialogs"] == 1

    # Cache miss on get_input_entity falls back cleanly to iter_dialogs
    counters["fail_get_input"] = True
    res3 = asyncio.run(reader.read_messages("@cached_chan", paths=paths))
    assert res3["count"] == 1
    assert counters["iter_dialogs"] == 2

    # Mid-stream AuthKeyDuplicatedError translates to SessionConflictError
    counters["fail_get_input"] = False
    counters["raise_dup"] = True
    with pytest.raises(SessionConflictError):
        asyncio.run(reader.read_messages("@cached_chan", paths=paths))


def test_build_message_url_and_merge_grouped_messages() -> None:
    assert build_message_url(-1001872719322, 42, username="aigc1024") == "https://t.me/aigc1024/42"
    assert build_message_url(-1001872719322, 42, entity_id=1872719322) == "https://t.me/c/1872719322/42"
    assert build_message_url(-1001872719322, 42) == "https://t.me/c/1872719322/42"

    m1 = {
        "id": 100,
        "date": "2026-11-28T10:00:00+08:00",
        "chat_id": -1001,
        "url": "https://t.me/chan/100",
        "grouped_id": 9001,
        "grouped_msg_ids": [100],
        "text": "",
        "links": ["https://a.example"],
        "views": 10,
        "forwards": 1,
        "replies_count": 0,
        "reactions": {"👍": 2},
        "media": {"kind": "photo", "size_bytes": 100},
        "media_items": [{"kind": "photo", "size_bytes": 100}],
        "noise_flags": [],
    }
    m2 = {
        "id": 101,
        "date": "2026-11-28T10:00:01+08:00",
        "chat_id": -1001,
        "url": "https://t.me/chan/101",
        "grouped_id": 9001,
        "grouped_msg_ids": [101],
        "text": "Album caption here",
        "links": ["https://a.example", "https://b.example"],
        "views": 50,
        "forwards": 3,
        "replies_count": 2,
        "reactions": {"👍": 3, "🔥": 4},
        "media": {"kind": "photo", "size_bytes": 200},
        "media_items": [{"kind": "photo", "size_bytes": 200}],
        "noise_flags": [],
    }
    merged = merge_grouped_messages([m1, m2])
    assert len(merged) == 1
    item = merged[0]
    assert item["id"] == 101
    assert item["text"] == "Album caption here"
    assert item["grouped_msg_ids"] == [100, 101]
    assert len(item["media_items"]) == 2
    assert item["links"] == ["https://a.example", "https://b.example"]
    assert item["views"] == 50
    assert item["reactions"] == {"👍": 5, "🔥": 4}


def test_dedup_digest_chats_collapses_cross_channel_reposts() -> None:
    body = (
        "OpenAI and Anthropic are tightening model weights distillation controls across enterprise cloud APIs "
        "while developers test new open benchmark suites."
    )
    blocks = [
        {
            "chat": {"id": -1001, "title": "Chan A", "username": "chan_a"},
            "count": 1,
            "messages": [
                {
                    "id": 10,
                    "url": "https://t.me/chan_a/10",
                    "text": body + "\n\nvia @chan_a",
                    "views": 100,
                    "forwards": 1,
                    "reactions": {},
                }
            ],
        },
        {
            "chat": {"id": -1002, "title": "Chan B", "username": "chan_b"},
            "count": 1,
            "messages": [
                {
                    "id": 20,
                    "url": "https://t.me/chan_b/20",
                    "text": body + "\n\n👉 https://t.me/chan_b",
                    "views": 500,
                    "forwards": 5,
                    "reactions": {"🔥": 3},
                }
            ],
        },
    ]
    updated, collapsed = dedup_digest_chats(blocks)
    assert collapsed == 1
    assert len(updated) == 1
    assert updated[0]["chat"]["username"] == "chan_b"
    rep = updated[0]["messages"][0]
    assert len(rep["also_in"]) == 1
    assert rep["also_in"][0]["username"] == "chan_a"


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
        datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc),
    ],
    ids=["fixture-date", "issue-date", "future-date"],
)
@pytest.mark.parametrize(
    "message_age",
    [timedelta(hours=2), timedelta(hours=24)],
    ids=["recent", "24h-boundary"],
)
def test_read_album_cursor_commits_max_grouped_id_and_digest_skips_blocked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    now: datetime,
    message_age: timedelta,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from telethon.tl import types
    from telethon.tl.types import Channel
    from tg_scout import reader
    from tg_scout.config import AppPaths
    from tg_scout.rules import RulesStore

    paths = AppPaths(
        config_path=tmp_path / "cfg.json",
        session_path=tmp_path / "sess.session",
        state_dir=tmp_path / "state",
        lock_path=tmp_path / "state" / "account.lock",
        cursors_path=tmp_path / "state" / "cursors.json",
        rules_path=tmp_path / "state" / "rules.json",
    )
    chan1 = Channel(id=401, title="GoodChan", photo=None, date=None, broadcast=True, megagroup=False, username="good_chan")
    chan2 = Channel(id=402, title="BlockedChan", photo=None, date=None, broadcast=True, megagroup=False, username="blocked_chan")
    dlg1 = SimpleNamespace(id=-1000000000401, title="GoodChan", entity=chan1, input_entity=chan1, archived=False, unread_count=0, pinned=False)
    dlg2 = SimpleNamespace(id=-1000000000402, title="BlockedChan", entity=chan2, input_entity=chan2, archived=False, unread_count=0, pinned=False)

    album_msgs = [
        SimpleNamespace(
            id=501,
            grouped_id=777,
            date=now - message_age,
            raw_text="Lead caption",
            entities=[],
            media=SimpleNamespace(photo=SimpleNamespace(sizes=[])),
            file=None,
            sender=None,
            views=10,
            forwards=0,
            replies=None,
            reactions=None,
            reply_to=None,
            fwd_from=None,
            action=None,
        ),
        SimpleNamespace(
            id=502,
            grouped_id=777,
            date=now - message_age,
            raw_text="",
            entities=[],
            media=SimpleNamespace(photo=SimpleNamespace(sizes=[])),
            file=None,
            sender=None,
            views=10,
            forwards=0,
            replies=None,
            reactions=None,
            reply_to=None,
            fwd_from=None,
            action=None,
        ),
    ]

    class FakeClient:
        async def __call__(self, req):
            return SimpleNamespace(
                filters=[
                    types.DialogFilter(
                        id=2,
                        title=types.TextWithEntities(text="Tech", entities=[]),
                        pinned_peers=[],
                        include_peers=[],
                        exclude_peers=[],
                        broadcasts=True,
                    )
                ]
            )

        async def iter_dialogs(self, limit=None):
            yield dlg1
            yield dlg2

        async def iter_messages(self, entity, **kwargs):
            for m in album_msgs:
                yield m

    @asynccontextmanager
    async def fake_open_client(_paths=None):
        yield FakeClient()

    monkeypatch.setattr(reader, "open_client", fake_open_client)
    # Keep duration parsing real and use the same clock as the message fixture.
    monkeypatch.setattr(reader, "parse_since", lambda value: parse_since(value, now=now))

    CursorStore(paths.cursors_path).set("bot", -1000000000401, 400, None)
    read_res = asyncio.run(reader.read_messages("@good_chan", cursor="bot", commit=True, paths=paths))
    assert read_res["count"] == 1
    assert read_res["messages"][0]["grouped_msg_ids"] == [501, 502]
    assert CursorStore(paths.cursors_path).get("bot", -1000000000401)["last_message_id"] == 502

    album_msgs.append(
        SimpleNamespace(**{
            **vars(album_msgs[0]),
            "id": 500,
            "grouped_id": None,
            "date": now - timedelta(hours=24, seconds=1),
            "raw_text": "Expired message",
        })
    )
    RulesStore(paths.rules_path).block_chat("@blocked_chan")
    digest_res = asyncio.run(reader.digest_folder("Tech", since="24h", paths=paths))
    assert digest_res["skipped_blocked_chats"] == 1
    assert digest_res["scanned_chats"] == 1
    assert digest_res["active_chats"] == 1
    assert digest_res["total_messages"] == 1
    assert digest_res["chats"][0]["chat"]["username"] == "good_chan"
    assert digest_res["chats"][0]["messages"][0]["grouped_msg_ids"] == [501, 502]
    digest_unblocked = asyncio.run(reader.digest_folder("Tech", since="24h", ignore_rules=True, no_dedup=True, paths=paths))
    assert digest_unblocked["skipped_blocked_chats"] == 0
    assert digest_unblocked["scanned_chats"] == 2
    assert digest_unblocked["active_chats"] == 2
    assert digest_unblocked["total_messages"] == 2
    assert all(chat["messages"][0]["grouped_msg_ids"] == [501, 502] for chat in digest_unblocked["chats"])

    # Advancing only the controlled clock expires the entire album.
    now += timedelta(days=1)
    digest_expired = asyncio.run(reader.digest_folder("Tech", since="24h", paths=paths))
    assert digest_expired["skipped_blocked_chats"] == 1
    assert digest_expired["scanned_chats"] == 1
    assert digest_expired["active_chats"] == 0
    assert digest_expired["total_messages"] == 0
    assert digest_expired["chats"] == []


def test_cursor_store_stage_monotonic_commit_and_discard(tmp_path: Path) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 100, "2026-12-10T09:00:00+08:00")

    # Staging an older/equal ID than committed is ignored.
    assert store.stage("radar", -1001, 100, "2026-12-10T09:00:00+08:00") is None
    assert store.stage("radar", -1001, 90, "2026-12-10T08:00:00+08:00") is None
    assert store.list_pending() == {}

    # Staging advances monotonically across paginated reads without mutating committed cursors.
    p1 = store.stage("radar", -1001, 150, "2026-12-11T08:00:00+08:00")
    assert p1 is not None and p1["last_message_id"] == 150
    p2 = store.stage("radar", -1001, 200, "2026-12-11T08:50:00+08:00")
    assert p2 is not None and p2["last_message_id"] == 200
    # Lower ID does not overwrite higher pending watermark.
    p_low = store.stage("radar", -1001, 175, "2026-12-11T08:20:00+08:00")
    assert p_low is not None and p_low["last_message_id"] == 200
    # Brand-new chat without prior committed cursor can also be staged.
    store.stage("radar", -1002, 55, "2026-12-11T08:55:00+08:00")
    assert store.get("radar", -1001)["last_message_id"] == 100
    assert store.get("radar", -1002) is None

    # Commit single chat first, then remaining chats.
    one = store.commit_pending("radar", chat_id=-1002)
    assert list(one.keys()) == ["-1002"]
    assert store.get("radar", -1002)["last_message_id"] == 55
    assert store.get_pending("radar", -1002) is None
    assert store.get_pending("radar", -1001)["last_message_id"] == 200

    rest = store.commit_pending("radar")
    assert list(rest.keys()) == ["-1001"]
    assert store.get("radar", -1001)["last_message_id"] == 200
    assert store.list_pending() == {}

    # Idempotent commit when nothing is pending.
    assert store.commit_pending("radar") == {}

    # Reset with pending_only discards pending without touching committed cursors.
    store.stage("radar", -1001, 250, "2026-12-11T10:00:00+08:00")
    assert store.reset("radar", pending_only=True) == 1
    assert store.list_pending() == {}
    assert store.get("radar", -1001)["last_message_id"] == 200


def test_read_and_digest_stage_pending_until_cursors_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from telethon.tl import types
    from telethon.tl.types import Channel
    from tg_scout import reader
    from tg_scout.config import AppPaths

    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    paths = AppPaths(
        config_path=tmp_path / "cfg.json",
        session_path=tmp_path / "sess.session",
        state_dir=tmp_path / "state",
        lock_path=tmp_path / "state" / "account.lock",
        cursors_path=tmp_path / "state" / "cursors.json",
        rules_path=tmp_path / "state" / "rules.json",
    )
    chan1 = Channel(id=601, title="ChanOne", photo=None, date=None, broadcast=True, megagroup=False, username="chan_one")
    chan2 = Channel(id=602, title="ChanTwo", photo=None, date=None, broadcast=True, megagroup=False, username="chan_two")
    dlg1 = SimpleNamespace(id=-1000000000601, title="ChanOne", entity=chan1, input_entity=chan1, archived=False, unread_count=0, pinned=False)
    dlg2 = SimpleNamespace(id=-1000000000602, title="ChanTwo", entity=chan2, input_entity=chan2, archived=False, unread_count=0, pinned=False)

    def _mk_msg(mid: int, text: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=mid,
            grouped_id=None,
            date=now - timedelta(hours=1),
            raw_text=text,
            entities=[],
            media=None,
            file=None,
            sender=None,
            views=10,
            forwards=0,
            replies=None,
            reactions=None,
            reply_to=None,
            fwd_from=None,
            action=None,
        )

    msgs_by_chan = {
        601: [_mk_msg(11, "one-11"), _mk_msg(12, "one-12")],
        602: [_mk_msg(21, "two-21")],
    }

    class FakeClient:
        async def __call__(self, req):
            return SimpleNamespace(
                filters=[
                    types.DialogFilter(
                        id=2,
                        title=types.TextWithEntities(text="Tech", entities=[]),
                        pinned_peers=[],
                        include_peers=[],
                        exclude_peers=[],
                        broadcasts=True,
                    )
                ]
            )

        async def iter_dialogs(self, limit=None):
            yield dlg1
            yield dlg2

        async def iter_messages(self, entity, **kwargs):
            min_id = kwargs.get("min_id") or 0
            seq = msgs_by_chan[entity.id]
            ordered = seq if kwargs.get("reverse") else list(reversed(seq))
            for m in ordered:
                if m.id > min_id:
                    yield m

    @asynccontextmanager
    async def fake_open_client(_paths=None):
        yield FakeClient()

    monkeypatch.setattr(reader, "open_client", fake_open_client)
    monkeypatch.setattr(reader, "parse_since", lambda value: parse_since(value, now=now))

    store = CursorStore(paths.cursors_path)
    store.set("radar", -1000000000601, 10, None)

    # Paginated dry reads stage monotonically without advancing committed cursor.
    p1 = asyncio.run(reader.read_messages("@chan_one", cursor="radar", limit=1, commit=False, paths=paths))
    assert p1["committed"] is False
    assert p1["staged"] is True
    assert store.get("radar", -1000000000601)["last_message_id"] == 10
    assert store.get_pending("radar", -1000000000601)["last_message_id"] == 11

    p2 = asyncio.run(
        reader.read_messages("@chan_one", cursor="radar", min_id=p1["next_min_id"], limit=5, commit=False, paths=paths)
    )
    assert p2["staged"] is True
    assert store.get_pending("radar", -1000000000601)["last_message_id"] == 12

    # Digest without --commit stages every active chat.
    d_res = asyncio.run(reader.digest_folder("Tech", since="24h", cursor="radar", commit=False, paths=paths))
    assert d_res["committed"] is False
    assert d_res["staged"] is True
    assert store.get_pending("radar", -1000000000602)["last_message_id"] == 21

    # Search queries with --cursor and commit=False do not stage partial results.
    s_res = asyncio.run(reader.read_messages("@chan_one", cursor="radar", search="one", commit=False, paths=paths))
    assert s_res["staged"] is False

    # Single atomic commit promotes both chats without touching Telegram again.
    committed = store.commit_pending("radar")
    assert set(committed.keys()) == {"-1000000000601", "-1000000000602"}
    assert store.get("radar", -1000000000601)["last_message_id"] == 12
    assert store.get("radar", -1000000000602)["last_message_id"] == 21
    assert store.list_pending() == {}
