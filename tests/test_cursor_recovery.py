from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from telethon.tl.types import Channel

from tg_scout import cli, cursors, reader
from tg_scout.config import AppPaths
from tg_scout.cursors import CursorStore
from tg_scout.extract import parse_since


@pytest.mark.parametrize("message_id", [90, 100])
def test_direct_commit_preserves_newer_id_and_metadata(tmp_path: Path, message_id: int) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    original = store.set("radar", -1001, 100, "2026-12-11T09:00:00+08:00")
    before = store.path.read_bytes()
    store.stage("radar", -1001, 150)

    assert store.set("radar", -1001, message_id, "older-date") == original
    assert store.path.read_bytes() == before
    assert store.get_pending("radar", -1001)["last_message_id"] == 150


def test_concurrent_staging_preserves_both_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    first_saving, release_first, second_started, second_saving = Event(), Event(), Event(), Event()
    save_pending = CursorStore._save_pending

    def delayed_save(self, data):
        if "-1001" in data.get("radar", {}) and "-1002" not in data["radar"]:
            first_saving.set()
            assert release_first.wait(5)
        if "-1002" in data.get("radar", {}):
            second_saving.set()
        return save_pending(self, data)

    def stage_second():
        second_started.set()
        return CursorStore(store.path).stage("radar", -1002, 200)

    monkeypatch.setattr(CursorStore, "_save_pending", delayed_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.stage, "radar", -1001, 100)
        try:
            assert first_saving.wait(5)
            second = pool.submit(stage_second)
            assert second_started.wait(5)
            wrote_before_release = second_saving.wait(0.25)
            if wrote_before_release:
                second.result(timeout=5)
        finally:
            release_first.set()
        first.result(timeout=5)
        second.result(timeout=5)

    assert not wrote_before_release
    assert set(store.list_pending()["radar"]) == {"-1001", "-1002"}


def test_failed_batch_replace_preserves_every_cursor_and_pending_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 10)
    store.set("radar", -1002, 20)
    store.stage("radar", -1001, 100)
    store.stage("radar", -1002, 200)
    before = store.path.read_bytes(), store.pending_path.read_bytes()
    replace = cursors.os.replace

    def fail_commit(source, target):
        if Path(target) == store.path:
            raise OSError("injected committed replace failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(cursors.os, "replace", fail_commit)
        with pytest.raises(OSError, match="committed replace"):
            store.commit_pending("radar")
    assert (store.path.read_bytes(), store.pending_path.read_bytes()) == before
    assert set(store.commit_pending("radar")) == {"-1001", "-1002"}
    assert store.get("radar", -1001)["last_message_id"] == 100
    assert store.get("radar", -1002)["last_message_id"] == 200
    assert store.list_pending() == {}


@pytest.mark.parametrize("operation", ["direct", "batch"])
def test_cleanup_failure_is_recoverable_without_rewriting_committed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 10)
    store.stage("radar", -1001, 100)
    store.stage("other-agent", -1002, 200)
    replace = cursors.os.replace

    def fail_cleanup(source, target):
        if Path(target) == store.pending_path:
            raise OSError("injected pending cleanup failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(cursors.os, "replace", fail_cleanup)
        with pytest.raises(OSError, match="pending cleanup"):
            if operation == "direct":
                store.set("radar", -1001, 100)
            else:
                store.commit_pending("radar")
    committed_bytes = store.path.read_bytes()
    assert store.get("radar", -1001)["last_message_id"] == 100
    assert store.get_pending("radar", -1001)["last_message_id"] == 100

    assert store.commit_pending("radar") == {}
    assert store.path.read_bytes() == committed_bytes
    assert set(store.list_pending()) == {"other-agent"}
    assert store.commit_pending("radar") == {}


def test_pending_replace_failure_preserves_previous_stage_and_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 10)
    store.stage("radar", -1001, 100)
    before = store.path.read_bytes(), store.pending_path.read_bytes()
    replace = cursors.os.replace

    def fail_stage(source, target):
        if Path(target) == store.pending_path:
            raise OSError("injected stage replace failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(cursors.os, "replace", fail_stage)
        with pytest.raises(OSError, match="stage replace"):
            store.stage("radar", -1001, 150)
    assert (store.path.read_bytes(), store.pending_path.read_bytes()) == before
    assert store.stage("radar", -1001, 150)["last_message_id"] == 150


def test_stale_pending_commit_never_rolls_back_newer_cursor(tmp_path: Path) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 200)
    store.stage("radar", -1002, 300)
    pending = store.list_pending()
    pending["radar"]["-1001"] = {"last_message_id": 100}
    store._save_pending(pending)

    assert set(store.commit_pending("radar")) == {"-1002"}
    assert store.get("radar", -1001)["last_message_id"] == 200
    assert store.list_pending() == {}


def test_invalid_batch_does_not_partially_commit(tmp_path: Path) -> None:
    store = CursorStore(tmp_path / "cursors.json")
    store.set("radar", -1001, 10)
    pending = {"radar": {"-1001": {"last_message_id": 100}, "-1002": {"last_message_id": "bad"}}}
    store._save_pending(pending)
    before = store.path.read_bytes(), store.pending_path.read_bytes()

    with pytest.raises(ValueError):
        store.commit_pending("radar")
    assert (store.path.read_bytes(), store.pending_path.read_bytes()) == before


@pytest.mark.parametrize("search", [None, "needle"])
def test_first_read_stages_oldest_page_and_search_never_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, search: str | None
) -> None:
    paths = AppPaths(
        config_path=tmp_path / "missing-config.json",
        session_path=tmp_path / "missing.session",
        state_dir=tmp_path,
        lock_path=tmp_path / "account.lock",
        cursors_path=tmp_path / "cursors.json",
    )
    seen = {}

    class FakeClient:
        async def iter_messages(self, entity, **kwargs):
            seen.update(kwargs)
            for message_id in ([1, 2, 3] if kwargs["reverse"] else [3, 2, 1]):
                from types import SimpleNamespace

                yield SimpleNamespace(id=message_id, raw_text="needle", date=None)

    @asynccontextmanager
    async def fake_client(_paths):
        yield FakeClient()

    async def fake_resolve(*args):
        return {"id": -1001, "entity": object()}

    monkeypatch.setattr(reader, "open_client", fake_client)
    monkeypatch.setattr(reader, "_resolve_single_chat", fake_resolve)
    monkeypatch.setattr(reader, "_public_chat_meta", lambda target: {"id": -1001})
    result = asyncio.run(reader.read_messages("channel", cursor="new-agent", search=search, limit=1, paths=paths))
    store = CursorStore(paths.cursors_path)

    assert store.get("new-agent", -1001) is None
    if search is None:
        assert result["reverse"] is True
        assert result["messages"][0]["id"] == 1
        assert store.get_pending("new-agent", -1001)["last_message_id"] == 1
        assert result["staged"] is True
    else:
        assert result["staged"] is False
        assert store.list_pending() == {}


def test_cli_commit_is_local_idempotent_and_reports_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TG_SCOUT_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setenv("TG_SCOUT_SESSION", str(tmp_path / "missing.session"))
    store = CursorStore(tmp_path / "cursors.json")
    store.stage("radar", -1001, 100)

    def forbidden(*args, **kwargs):
        pytest.fail("Local cursor commands must not open Telegram")

    monkeypatch.setattr(reader, "open_client", forbidden)
    with monkeypatch.context() as patch:
        patch.setattr(cursors.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("injected write failure")))
        assert cli.main(["cursors", "commit", "radar"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error"]["type"] == "OSError"
    assert store.get("radar", -1001) is None
    assert store.get_pending("radar", -1001)["last_message_id"] == 100

    assert cli.main(["cursors", "commit", "radar"]) == 0
    assert json.loads(capsys.readouterr().out)["committed"] == 1
    assert cli.main(["cursors", "commit", "radar"]) == 0
    assert json.loads(capsys.readouterr().out)["committed"] == 0


@pytest.fixture
def digest_cursor_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    now = datetime(2026, 12, 11, 9, tzinfo=timezone.utc)
    paths = AppPaths(
        config_path=tmp_path / "missing-config.json",
        session_path=tmp_path / "missing.session",
        state_dir=tmp_path,
        lock_path=tmp_path / "account.lock",
        cursors_path=tmp_path / "cursors.json",
    )
    entity = Channel(id=1, title="Feed", photo=None, date=None, broadcast=True, megagroup=False)
    chat = {
        "id": -1001, "entity_id": 1, "title": "Feed", "username": None,
        "kind": "channel", "entity": entity, "is_forum": False,
        "archived": False, "unread_count": 0,
    }
    messages = [
        SimpleNamespace(id=message_id, raw_text=f"message {message_id}", date=now - age)
        for message_id, age in [
            (0, timedelta(days=2)),
            (1, timedelta(hours=3)),
            (2, timedelta(hours=2)),
            (3, timedelta(hours=1)),
        ]
    ]
    calls = []

    class FakeClient:
        async def iter_messages(self, _entity, **kwargs):
            calls.append(kwargs)
            ordered = messages if kwargs["reverse"] else list(reversed(messages))
            for message in ordered:
                if message.id > (kwargs.get("min_id") or 0):
                    yield message

    @asynccontextmanager
    async def fake_client(_paths):
        yield FakeClient()

    async def fake_collect(*args, **kwargs):
        return [chat], [{"id": 1, "title": "Tech", "chat_ids": [-1001]}], {}

    monkeypatch.setattr(reader, "open_client", fake_client)
    monkeypatch.setattr(reader, "_collect_dialogs_and_folders", fake_collect)
    monkeypatch.setattr(reader, "parse_since", lambda value: parse_since(value, now=now))
    return paths, calls


@pytest.mark.parametrize("initial_id", [None, 1], ids=["new-cursor", "existing-cursor"])
@pytest.mark.parametrize("inline_commit", [False, True], ids=["staged-commit", "inline-commit"])
def test_digest_limited_cursor_commit_resumes_without_skipping(
    digest_cursor_fixture, initial_id: int | None, inline_commit: bool
) -> None:
    paths, calls = digest_cursor_fixture
    store = CursorStore(paths.cursors_path)
    if initial_id is not None:
        store.set("radar", -1001, initial_id)
    observed = []

    for _ in range(2):
        before = store.get("radar", -1001)
        result = asyncio.run(
            reader.digest_folder("Tech", since="24h", per_chat_limit=1, cursor="radar", commit=inline_commit, paths=paths)
        )
        ids = [message["id"] for chat in result["chats"] for message in chat["messages"]]
        observed.append(ids[0] if ids else None)
        if inline_commit:
            assert result["staged"] is False
            assert result["committed"] is bool(ids)
        else:
            assert store.get("radar", -1001) == before
            assert result["staged"] is bool(ids)
            assert result["committed"] is False
            committed = store.commit_pending("radar")
            assert bool(committed) is bool(ids)
        assert store.list_pending() == {}

    expected = [1, 2] if initial_id is None else [2, 3]
    assert observed == expected
    assert store.get("radar", -1001)["last_message_id"] == expected[-1]
    assert [call["min_id"] for call in calls] == [initial_id or 0, expected[0]]
    assert all(call["reverse"] is True for call in calls)


def test_digest_without_cursor_keeps_newest_first_and_never_stages(digest_cursor_fixture) -> None:
    paths, calls = digest_cursor_fixture
    store = CursorStore(paths.cursors_path)
    for inline_commit in (False, True):
        result = asyncio.run(reader.digest_folder("Tech", since="24h", per_chat_limit=1, commit=inline_commit, paths=paths))
        assert result["chats"][0]["messages"][0]["id"] == 3
        assert result["staged"] is False
        assert result["committed"] is False
    assert store.list_all() == {}
    assert store.list_pending() == {}
    assert all(call["reverse"] is False and call.get("min_id") is None for call in calls)


@pytest.mark.parametrize("inline_commit", [False, True], ids=["staged-commit", "inline-commit"])
def test_digest_cursor_advances_for_deduped_messages_and_albums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inline_commit: bool
) -> None:
    now = datetime(2026, 12, 11, 9, tzinfo=timezone.utc)
    paths = AppPaths(
        config_path=tmp_path / "missing-config.json",
        session_path=tmp_path / "missing.session",
        state_dir=tmp_path,
        lock_path=tmp_path / "account.lock",
        cursors_path=tmp_path / "cursors.json",
    )
    chan_low = Channel(id=1, title="LowViews", photo=None, date=None, broadcast=True, megagroup=False)
    chan_dropped = Channel(id=3, title="DroppedOnly", photo=None, date=None, broadcast=True, megagroup=False)
    chan_high = Channel(id=2, title="HighViews", photo=None, date=None, broadcast=True, megagroup=False)

    def _chat(chat_id: int, entity_id: int, title: str, entity: Channel) -> dict:
        return {
            "id": chat_id,
            "entity_id": entity_id,
            "title": title,
            "username": None,
            "kind": "channel",
            "entity": entity,
            "is_forum": False,
            "archived": False,
            "unread_count": 0,
        }

    chat_low = _chat(-1001, 1, "LowViews", chan_low)
    chat_dropped = _chat(-1003, 3, "DroppedOnly", chan_dropped)
    chat_high = _chat(-1002, 2, "HighViews", chan_high)
    duplicate_text = (
        "OpenAI and Anthropic are tightening model weights distillation controls across enterprise cloud APIs "
        "while developers test new open benchmark suites."
    )
    messages = {
        -1001: [
            SimpleNamespace(id=10, grouped_id=None, raw_text="Unique weather update", date=now - timedelta(hours=2), views=10),
            SimpleNamespace(id=11, grouped_id=777, raw_text=duplicate_text, date=now - timedelta(hours=2), views=10),
            SimpleNamespace(id=12, grouped_id=777, raw_text="", date=now - timedelta(hours=2), views=10),
        ],
        -1003: [
            SimpleNamespace(id=31, grouped_id=None, raw_text=duplicate_text, date=now - timedelta(hours=2), views=5),
        ],
        -1002: [
            SimpleNamespace(id=21, grouped_id=None, raw_text=duplicate_text, date=now - timedelta(hours=2), views=500),
        ],
    }
    entity_chat_ids = {1: -1001, 3: -1003, 2: -1002}

    class FakeClient:
        async def iter_messages(self, entity, **kwargs):
            seq = messages[entity_chat_ids[entity.id]]
            min_id = kwargs.get("min_id") or 0
            ordered = seq if kwargs.get("reverse") else list(reversed(seq))
            for message in ordered:
                if message.id > min_id:
                    yield message

    @asynccontextmanager
    async def fake_client(_paths):
        yield FakeClient()

    async def fake_collect(*args, **kwargs):
        return (
            [chat_low, chat_dropped, chat_high],
            [{"id": 1, "title": "Tech", "chat_ids": [-1001, -1003, -1002]}],
            {},
        )

    monkeypatch.setattr(reader, "open_client", fake_client)
    monkeypatch.setattr(reader, "_collect_dialogs_and_folders", fake_collect)
    monkeypatch.setattr(reader, "parse_since", lambda value: parse_since(value, now=now))
    monkeypatch.setattr(reader, "_DIGEST_SLEEP_SECONDS", 0.0)

    store = CursorStore(paths.cursors_path)
    first = asyncio.run(
        reader.digest_folder("Tech", since="24h", cursor="radar", commit=inline_commit, paths=paths)
    )
    assert first["dedup_collapsed"] == 2
    assert first["active_chats"] == 2
    rep = next(chat for chat in first["chats"] if chat["chat"]["id"] == -1002)
    assert rep["messages"][0]["also_in"][0]["chat_id"] in {-1001, -1003}
    assert {entry["chat_id"] for entry in rep["messages"][0]["also_in"]} == {-1001, -1003}
    if inline_commit:
        assert first["committed"] is True
        assert first["staged"] is False
    else:
        assert first["committed"] is False
        assert first["staged"] is True
        pending = store.list_pending()
        assert pending["radar"]["-1001"]["last_message_id"] == 12  # album max id, not "kept" id 10
        assert pending["radar"]["-1003"]["last_message_id"] == 31  # fully collapsed chat still advances
        assert pending["radar"]["-1002"]["last_message_id"] == 21
        assert set(store.commit_pending("radar")) == {"-1001", "-1003", "-1002"}
        assert store.list_pending() == {}
    assert store.get("radar", -1001)["last_message_id"] == 12
    assert store.get("radar", -1003)["last_message_id"] == 31
    assert store.get("radar", -1002)["last_message_id"] == 21

    replay = asyncio.run(
        reader.digest_folder("Tech", since="24h", cursor="radar", commit=True, paths=paths)
    )
    assert replay["active_chats"] == 0
    assert replay["total_messages"] == 0
    assert replay["chats"] == []
    assert replay["staged"] is False
    assert store.get("radar", -1001)["last_message_id"] == 12
    assert store.get("radar", -1003)["last_message_id"] == 31
    assert store.get("radar", -1002)["last_message_id"] == 21
    assert store.list_pending() == {}
