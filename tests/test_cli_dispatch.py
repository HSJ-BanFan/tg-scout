from __future__ import annotations

import json
from pathlib import Path

import pytest

from tg_scout import cli
from tg_scout.cursors import CursorStore
from tg_scout.rules import RulesStore
from tg_scout.session import RateLimitError, SessionConflictError


@pytest.mark.parametrize("command, action", [("cursors", "list"), ("rules", "show")])
@pytest.mark.parametrize("before, after, expected", [
    ([], [], "json"),
    (["--format", "json"], [], "json"),
    (["--format", "md"], [], "md"),
    ([], ["--format", "json"], "json"),
    ([], ["--format", "md"], "md"),
    (["--format", "md"], ["--format", "json"], "json"),
    (["--format", "json"], ["--format", "md"], "md"),
])
def test_cli_nested_format_positions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    action: str,
    before: list[str],
    after: list[str],
    expected: str,
) -> None:
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TG_SCOUT_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("TG_SCOUT_SESSION", str(tmp_path / "absent.session"))

    assert cli.main([command, *before, action, *after]) == 0
    output = capsys.readouterr().out
    if expected == "md":
        assert output.startswith(f"# {command.title()}\n")
    else:
        assert json.loads(output)["kind"] == command


def test_cli_status_dispatches_and_outputs_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fake_fetch_status():
        return {
            "ok": True,
            "authorized": True,
            "proxy": "none",
            "allowed_chat_count": 12,
        }

    monkeypatch.setattr(cli.reader, "fetch_status", fake_fetch_status)
    code = cli.main(["status"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["authorized"] is True
    assert out["allowed_chat_count"] == 12


def test_cli_read_dispatches_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict = {}

    async def fake_read_messages(chat_ref: str, **kwargs):
        captured["chat_ref"] = chat_ref
        captured["kwargs"] = kwargs
        return {
            "kind": "read",
            "chat": {"id": -1001, "title": "Chan", "username": "chan", "kind": "channel"},
            "count": 0,
            "messages": [],
            "truncated": False,
            "has_more": False,
            "next_offset_id": None,
        }

    monkeypatch.setattr(cli.reader, "read_messages", fake_read_messages)
    code = cli.main(
        [
            "read",
            "@chan",
            "--since",
            "24h",
            "--search",
            "agent",
            "--topic",
            "15",
            "--cursor",
            "radar",
            "--commit",
            "--limit",
            "25",
            "--max-chars",
            "12000",
            "--exclude-bots",
            "--min-views",
            "100",
            "--offset-id",
            "500",
            "--format",
            "json",
        ]
    )
    assert code == 0
    assert captured["chat_ref"] == "@chan"
    kw = captured["kwargs"]
    assert kw["since"] == "24h"
    assert kw["search"] == "agent"
    assert kw["topic"] == 15
    assert kw["cursor"] == "radar"
    assert kw["commit"] is True
    assert kw["limit"] == 25
    assert kw["max_chars"] == 12000
    assert kw["exclude_bots"] is True
    assert kw["min_views"] == 100
    assert kw["offset_id"] == 500
    assert kw["drop_noise"] is False
    assert kw["ignore_rules"] is False
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "read"


def test_cli_digest_dispatches_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict = {}

    async def fake_digest_folder(folder_name: str, **kwargs):
        captured["folder_name"] = folder_name
        captured["kwargs"] = kwargs
        return {
            "kind": "digest",
            "folder": folder_name,
            "since": kwargs.get("since"),
            "scanned_chats": 0,
            "active_chats": 0,
            "total_messages": 0,
            "chats": [],
            "truncated": False,
        }

    monkeypatch.setattr(cli.reader, "digest_folder", fake_digest_folder)
    code = cli.main(
        [
            "digest",
            "--folder",
            "频道·技术AI",
            "--since",
            "48h",
            "--per-chat",
            "10",
            "--cursor",
            "content-studio",
            "--exclude-bots",
            "--min-views",
            "50",
            "--drop-noise",
            "--ignore-rules",
            "--no-dedup",
            "--max-chars",
            "20000",
            "--format",
            "md",
        ]
    )
    assert code == 0
    assert captured["folder_name"] == "频道·技术AI"
    assert captured["kwargs"]["since"] == "48h"
    assert captured["kwargs"]["per_chat_limit"] == 10
    assert captured["kwargs"]["cursor"] == "content-studio"
    assert captured["kwargs"]["commit"] is False
    assert captured["kwargs"]["drop_noise"] is True
    assert captured["kwargs"]["ignore_rules"] is True
    assert captured["kwargs"]["no_dedup"] is True
    assert "频道·技术AI" in capsys.readouterr().out


def test_cli_rules_subcommands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(state_dir))

    assert cli.main(["rules", "add-stopword", "spamword"]) == 0
    assert "spamword" in json.loads(capsys.readouterr().out)["rules"]["stopwords"]

    assert cli.main(["rules", "add-regex", "promo", r"free\s+btc"]) == 0
    assert len(json.loads(capsys.readouterr().out)["rules"]["regex"]) == 1

    assert cli.main(["rules", "block-chat", "@badchan"]) == 0
    assert "@badchan" in json.loads(capsys.readouterr().out)["rules"]["blocked_chats"]

    assert cli.main(["rules", "block-sender", "@baduser"]) == 0
    assert "@baduser" in json.loads(capsys.readouterr().out)["rules"]["blocked_senders"]

    assert cli.main(["rules", "show", "--format", "md"]) == 0
    assert "spamword" in capsys.readouterr().out

    assert cli.main(["rules", "rm-stopword", "spamword"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "rm-regex", "promo"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "unblock-chat", "@badchan"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "unblock-sender", "@baduser"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "reset"]) == 0
    capsys.readouterr()
    assert RulesStore(state_dir / "rules.json").show()["stopwords"] == []


def test_cli_cursors_list_and_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(state_dir))

    store = CursorStore(state_dir / "cursors.json")
    store.set("bot-a", -1001, 111, "2026-11-28T10:00:00+08:00")

    assert cli.main(["cursors", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert "bot-a" in str(listed)

    assert cli.main(["cursors", "reset", "bot-a", "--chat", "-1001"]) == 0
    reset_out = json.loads(capsys.readouterr().out)
    assert reset_out is not None
    assert CursorStore(state_dir / "cursors.json").get("bot-a", -1001) is None


def test_cli_cursors_commit_and_pending_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(state_dir))

    store = CursorStore(state_dir / "cursors.json")
    store.set("radar", -1001, 100, "2026-12-10T09:00:00+08:00")
    store.stage("radar", -1001, 150, "2026-12-11T08:00:00+08:00")
    store.stage("radar", -1002, 200, "2026-12-11T08:30:00+08:00")

    assert cli.main(["cursors", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["cursors"]["radar"]["-1001"]["last_message_id"] == 100
    assert listed["pending"]["radar"]["-1001"]["last_message_id"] == 150
    assert listed["pending"]["radar"]["-1002"]["last_message_id"] == 200

    assert cli.main(["cursors", "list", "--format", "md"]) == 0
    md_list = capsys.readouterr().out
    assert "Pending" in md_list and "pending_id=150" in md_list

    assert cli.main(["cursors", "commit", "radar", "--chat", "-1001"]) == 0
    commit_one = json.loads(capsys.readouterr().out)
    assert commit_one["action"] == "commit"
    assert commit_one["committed"] == 1
    assert CursorStore(state_dir / "cursors.json").get("radar", -1001)["last_message_id"] == 150
    assert CursorStore(state_dir / "cursors.json").get("radar", -1002) is None

    assert cli.main(["cursors", "reset", "radar", "--pending-only", "--format", "md"]) == 0
    md_reset = capsys.readouterr().out
    assert "pending" in md_reset.lower()
    assert CursorStore(state_dir / "cursors.json").list_pending() == {}
    assert CursorStore(state_dir / "cursors.json").get("radar", -1001)["last_message_id"] == 150

    store.stage("radar", -1002, 210, "2026-12-11T08:45:00+08:00")
    assert cli.main(["cursors", "commit", "radar", "--format", "md"]) == 0
    md_commit = capsys.readouterr().out
    assert "Committed `radar`: 1 chats updated" in md_commit
    assert CursorStore(state_dir / "cursors.json").get("radar", -1002)["last_message_id"] == 210


@pytest.mark.parametrize(
    ("exc", "expected_substr"),
    [
        (PermissionError("Private DMs and bot chats are blocked"), "PermissionError"),
        (LookupError("Chat not found"), "LookupError"),
        (ValueError("Ambiguous chat match"), "ValueError"),
        (RateLimitError(15, "Flood wait"), "RateLimit"),
        (SessionConflictError("auth_key conflict"), "SessionConflictError"),
    ],
)
def test_cli_error_returns_nonzero_and_json_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
    expected_substr: str,
) -> None:
    async def fail_status():
        raise exc

    monkeypatch.setattr(cli.reader, "fetch_status", fail_status)
    code = cli.main(["status"])
    assert code != 0
    captured = capsys.readouterr()
    combined = (captured.out or "") + (captured.err or "")
    parsed = json.loads(combined.strip())
    assert parsed.get("ok") is False or "error" in parsed
    assert expected_substr.lower() in combined.lower() or "error" in combined.lower()
