from __future__ import annotations

import json
from pathlib import Path

import pytest
import socks

from tg_scout import cli, session
from tg_scout.config import load_config


@pytest.fixture(autouse=True)
def clear_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TG_SCOUT_PROXY", raising=False)


def config_file(tmp_path: Path, **fields: object) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"api_id": 123, "api_hash": "synthetic-api-hash", **fields}), encoding="utf-8")
    return path


@pytest.mark.parametrize("fields", [
    {},
    {"proxy": "socks5://config.local:1080"},
    {"proxy_config": {"protocol": "socks5", "host": "config.local", "port": 1080}},
    {"proxy_config": {"protocol": "invalid", "host": "config.local", "port": 1080}, "proxy": "invalid"},
])
def test_explicit_override_has_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict) -> None:
    monkeypatch.setenv("TG_SCOUT_PROXY", "  http://127.0.0.1:7890  ")
    loaded = load_config(config_file(tmp_path, **fields))
    assert loaded.proxy == (socks.HTTP, "127.0.0.1", 7890)
    assert loaded.proxy_redacted == "http://127.0.0.1:7890"


@pytest.mark.parametrize("override", [None, "", "  \t "])
@pytest.mark.parametrize("fields, expected", [
    ({}, None),
    ({"proxy": "http://config.local:8080"}, (socks.HTTP, "config.local", 8080)),
    ({"proxy_config": {"protocol": "socks5", "host": "config.local", "port": 1080}, "proxy": "invalid"}, (socks.SOCKS5, "config.local", 1080)),
])
def test_absent_or_empty_override_preserves_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str | None, fields: dict, expected: tuple | None) -> None:
    if override is not None:
        monkeypatch.setenv("TG_SCOUT_PROXY", override)
    assert load_config(config_file(tmp_path, **fields)).proxy == expected


@pytest.mark.parametrize("value", [
    "ftp://private-user:private-password@127.0.0.1:21",
    "http://private-user:private-password@127.0.0.1:invalid",
    "http://private-user:private-password@[::1:7890",
    "http://private-user:private-password@exam／ple.local:7890",
])
def test_invalid_override_fails_before_config_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TG_SCOUT_PROXY", value)

    def unexpected_io(*args, **kwargs):
        pytest.fail("Invalid proxy override must fail before configuration I/O")

    with monkeypatch.context() as io_patch:
        io_patch.setattr(Path, "exists", unexpected_io)
        io_patch.setattr(Path, "read_text", unexpected_io)
        with pytest.raises(ValueError, match="Invalid TG_SCOUT_PROXY") as error:
            load_config(tmp_path / "unread.json")
    assert "private-user" not in str(error.value)
    assert "private-password" not in str(error.value)
    assert error.value.__suppress_context__


def test_invalid_override_native_status_never_reads_session_or_connects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("TG_SCOUT_CONFIG", str(config_file(tmp_path)))
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TG_SCOUT_PROXY", "http://private-user:private-password@exam／ple.local:7890")
    calls = []

    def unexpected_session_or_client(*args, **kwargs):
        calls.append(True)
        raise AssertionError("Invalid proxy override must fail before session or client I/O")

    monkeypatch.setattr(session, "load_readonly_memory_session", unexpected_session_or_client)
    monkeypatch.setattr(session, "TelegramClient", unexpected_session_or_client)
    assert cli.main(["status", "--format", "json"]) == 1
    captured = capsys.readouterr()
    assert not calls
    assert json.loads(captured.err)["error"]["type"] == "ValueError"
    assert "Invalid TG_SCOUT_PROXY" in captured.err
    assert "private-user" not in captured.err
    assert "private-password" not in captured.err
    assert "synthetic-api-hash" not in captured.err


@pytest.mark.parametrize("fields, expected", [
    ({}, None),
    ({"proxy": "http://config.local:8080"}, (socks.HTTP, "config.local", 8080)),
])
def test_generic_proxy_environment_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict, expected: tuple | None) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "invalid-generic-proxy")
    assert load_config(config_file(tmp_path, **fields)).proxy == expected


def test_override_authentication_is_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_SCOUT_PROXY", "socks5://private-user:private-password@127.0.0.1:7890")
    loaded = load_config(config_file(tmp_path))
    assert loaded.proxy == (socks.SOCKS5, "127.0.0.1", 7890, True, "private-user", "private-password")
    assert loaded.proxy_redacted == "socks5://***@127.0.0.1:7890"
    for secret in ("private-user", "private-password", "synthetic-api-hash"):
        assert secret not in f"{loaded!r} {loaded.proxy_redacted}"


@pytest.mark.parametrize("fields", [{"api_id": 0}, {"api_hash": ""}])
def test_valid_override_still_requires_api_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict) -> None:
    monkeypatch.setenv("TG_SCOUT_PROXY", "http://127.0.0.1:7890")
    with pytest.raises(ValueError):
        load_config(config_file(tmp_path, **fields))
