from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import socks
from telethon.crypto import AuthKey

from tg_scout.config import AppPaths, LoadedConfig, load_config, resolve_paths
from tg_scout.session import (
    RateLimitError,
    SessionConflictError,
    account_lock,
    load_readonly_memory_session,
    translate_telethon_error,
)


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.mark.parametrize("field, value", [
    ("api_id", 123.9), ("port", 8080.9),
    ("api_id", 0.9), ("port", 0.9),
    ("api_id", -1.9), ("port", -1.9),
    ("api_id", True), ("port", True),
    ("api_id", False), ("port", False),
])
def test_load_config_rejects_non_integer_fields(tmp_path: Path, field: str, value: object) -> None:
    payload = {"api_id": 123, "api_hash": "synthetic"}
    if field == "api_id":
        payload[field] = value
    else:
        payload["proxy_config"] = {"protocol": "http", "host": "127.0.0.1", "port": value}
    path = _write_json(tmp_path / "config.json", payload)

    with pytest.raises(ValueError, match=f"(?i){field}") as exc:
        load_config(path)
    assert "integer" in str(exc.value)


@pytest.mark.parametrize("api_id", [123, "123", 123.0])
@pytest.mark.parametrize("port", [8080, "8080", 8080.0])
def test_load_config_preserves_integer_fields(tmp_path: Path, api_id: object, port: object) -> None:
    path = _write_json(
        tmp_path / "config.json",
        {
            "api_id": api_id,
            "api_hash": "synthetic",
            "proxy_config": {"protocol": "http", "host": "127.0.0.1", "port": port},
        },
    )

    loaded = load_config(path)
    assert loaded.api_id == 123
    assert type(loaded.api_id) is int
    assert loaded.proxy == (socks.HTTP, "127.0.0.1", 8080)
    assert type(loaded.proxy[2]) is int


def _create_telethon_session_db(
    db_path: Path,
    *,
    dc_id: int = 5,
    server_address: str = "149.154.171.5",
    port: int = 443,
    auth_key_bytes: bytes | None = None,
) -> bytes:
    key_bytes = auth_key_bytes or (b"\xab" * 256)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE sessions (
                dc_id INTEGER PRIMARY KEY,
                server_address TEXT,
                port INTEGER,
                auth_key BLOB,
                takeout_id INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE entities (
                id INTEGER PRIMARY KEY,
                hash INTEGER NOT NULL,
                username TEXT,
                phone INTEGER,
                name TEXT,
                date INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO sessions (dc_id, server_address, port, auth_key, takeout_id) VALUES (?, ?, ?, ?, ?)",
            (dc_id, server_address, port, key_bytes, None),
        )
        conn.execute(
            "INSERT INTO entities (id, hash, username, phone, name, date) VALUES (?, ?, ?, ?, ?, ?)",
            (-1001234567890, 99887766, "tech_channel", None, "Tech Channel", 1700000000),
        )
        conn.commit()
    finally:
        conn.close()
    return key_bytes


def test_resolve_paths_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = tmp_path / "custom_cfg.json"
    sess = tmp_path / "custom.session"
    state = tmp_path / "state_dir"
    monkeypatch.setenv("TG_SCOUT_CONFIG", str(cfg))
    monkeypatch.setenv("TG_SCOUT_SESSION", str(sess))
    monkeypatch.setenv("TG_SCOUT_STATE_DIR", str(state))

    paths = resolve_paths()
    assert isinstance(paths, AppPaths)
    assert paths.config_path == cfg
    assert paths.session_path == sess
    assert paths.state_dir == state
    assert paths.lock_path.parent == state
    assert paths.cursors_path.parent == state


def test_resolve_paths_standard_and_astrbot_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("TG_SCOUT_CONFIG", raising=False)
    monkeypatch.delenv("TG_SCOUT_SESSION", raising=False)
    monkeypatch.delenv("TG_SCOUT_STATE_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    # 1. Neither standard nor AstrBot exists -> defaults to ~/.config/tg-scout/
    paths = resolve_paths()
    std_dir = tmp_path / ".config" / "tg-scout"
    assert paths.config_path == std_dir / "config.json"
    assert paths.session_path == std_dir / "user_session.session"

    # 2. AstrBot files exist -> auto-detects AstrBot fallback
    astr_cfg = tmp_path / ".astrbot" / "data" / "config" / "astrbot_plugin_telegram_forwarder_config.json"
    astr_sess = tmp_path / ".astrbot" / "data" / "plugin_data" / "astrbot_plugin_telegram_forwarder" / "user_session.session"
    astr_cfg.parent.mkdir(parents=True, exist_ok=True)
    astr_sess.parent.mkdir(parents=True, exist_ok=True)
    astr_cfg.write_text("{}", encoding="utf-8")
    astr_sess.write_bytes(b"")

    paths = resolve_paths()
    assert paths.config_path == astr_cfg
    assert paths.session_path == astr_sess

    # 3. Standard ~/.config/tg-scout/ takes precedence over AstrBot when present
    std_dir.mkdir(parents=True, exist_ok=True)
    (std_dir / "config.json").write_text("{}", encoding="utf-8")
    (std_dir / "user_session.session").write_bytes(b"")

    paths = resolve_paths()
    assert paths.config_path == std_dir / "config.json"
    assert paths.session_path == std_dir / "user_session.session"


def test_load_config_empty_proxy_config_means_direct(tmp_path: Path) -> None:
    cfg_path = _write_json(
        tmp_path / "cfg.json",
        {
            "api_id": 123456,
            "api_hash": "super_secret_hash_value",
            "proxy_config": {
                "protocol": "socks5",
                "host": "",
                "port": 0,
                "username": "",
                "password": "",
            },
            "proxy": "",
        },
    )
    loaded = load_config(cfg_path)
    assert isinstance(loaded, LoadedConfig)
    assert loaded.api_id == 123456
    assert loaded.api_hash == "super_secret_hash_value"
    assert loaded.proxy is None


@pytest.mark.parametrize(
    ("proxy_config", "expected"),
    [
        (
            {"protocol": "socks5", "host": "127.0.0.1", "port": 1080, "username": "", "password": ""},
            (socks.SOCKS5, "127.0.0.1", 1080),
        ),
        (
            {"protocol": "http", "host": "proxy.local", "port": 8080, "username": "u1", "password": "p1"},
            (socks.HTTP, "proxy.local", 8080, True, "u1", "p1"),
        ),
        (
            {"protocol": "socks4", "host": "10.0.0.2", "port": 1081, "username": "u4", "password": ""},
            (socks.SOCKS4, "10.0.0.2", 1081, True, "u4"),
        ),
    ],
)
def test_load_config_proxy_config_dict(tmp_path: Path, proxy_config: dict, expected: tuple) -> None:
    cfg_path = _write_json(
        tmp_path / "cfg.json",
        {
            "api_id": 123456,
            "api_hash": "secret_hash_abc",
            "proxy_config": proxy_config,
            "proxy": "http://fallback-should-be-ignored:9999",
        },
    )
    loaded = load_config(cfg_path)
    assert loaded.proxy == expected


def test_load_config_proxy_url_fallback(tmp_path: Path) -> None:
    cfg_path = _write_json(
        tmp_path / "cfg.json",
        {
            "api_id": 123456,
            "api_hash": "secret_hash_abc",
            "proxy_config": {"protocol": "socks5", "host": "", "port": 0, "username": "", "password": ""},
            "proxy": "socks5://alice:s3cr3tPass@127.0.0.1:7890",
        },
    )
    loaded = load_config(cfg_path)
    assert loaded.proxy == (socks.SOCKS5, "127.0.0.1", 7890, True, "alice", "s3cr3tPass")
    assert "s3cr3tPass" not in loaded.proxy_redacted
    assert "127.0.0.1" in loaded.proxy_redacted


@pytest.mark.parametrize(
    "bad_proxy_section",
    [
        {"proxy_config": {"protocol": "ftp", "host": "127.0.0.1", "port": 1080}},
        {"proxy_config": {"protocol": "socks5", "host": "", "port": 1080}},
        {"proxy_config": {"protocol": "socks5", "host": "127.0.0.1", "port": 70000}},
        {"proxy_config": {"protocol": "http", "host": "127.0.0.1", "port": 8080, "username": "only_user", "password": ""}},
        {"proxy_config": {"protocol": "socks4", "host": "127.0.0.1", "port": 1080, "username": "u", "password": "p"}},
        {"proxy": "not-a-valid-proxy-url"},
        {"proxy": "ftp://127.0.0.1:21"},
        {"proxy": "http://user_only@127.0.0.1:8080"},
    ],
)
def test_load_config_fail_closed_on_malformed_proxy(tmp_path: Path, bad_proxy_section: dict) -> None:
    payload = {"api_id": 123456, "api_hash": "secret_hash_abc", **bad_proxy_section}
    cfg_path = _write_json(tmp_path / "bad_cfg.json", payload)
    with pytest.raises((ValueError, TypeError)):
        load_config(cfg_path)


def test_loaded_config_redacts_secrets(tmp_path: Path) -> None:
    cfg_path = _write_json(
        tmp_path / "cfg.json",
        {
            "api_id": 987654321,
            "api_hash": "very_secret_api_hash_xyz",
            "proxy_config": {
                "protocol": "socks5",
                "host": "127.0.0.1",
                "port": 1080,
                "username": "proxyuser",
                "password": "proxypassword999",
            },
        },
    )
    loaded = load_config(cfg_path)
    rendered = f"{loaded!r} {loaded} {loaded.proxy_redacted}"
    assert "very_secret_api_hash_xyz" not in rendered
    assert "proxypassword999" not in rendered
    assert "987654321" not in rendered


def test_load_readonly_memory_session(tmp_path: Path) -> None:
    db_path = tmp_path / "user_session.session"
    key_bytes = _create_telethon_session_db(db_path, dc_id=5, server_address="149.154.171.5", port=443)
    before_bytes = db_path.read_bytes()

    mem = load_readonly_memory_session(db_path)
    assert mem.dc_id == 5
    assert mem.server_address == "149.154.171.5"
    assert mem.port == 443
    assert isinstance(mem.auth_key, AuthKey)
    assert mem.auth_key.key == key_bytes
    assert db_path.read_bytes() == before_bytes


def test_load_readonly_memory_session_preloads_entities(tmp_path: Path) -> None:
    db_path = tmp_path / "user_session.session"
    _create_telethon_session_db(db_path)
    mem = load_readonly_memory_session(db_path)
    row = mem.get_entity_rows_by_id(-1001234567890)
    assert row is not None
    assert row[1] == 99887766
    assert mem.get_entity_rows_by_username("tech_channel") is not None


def test_load_readonly_memory_session_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_readonly_memory_session(tmp_path / "missing.session")


def test_account_lock_sequential_and_timeout(tmp_path: Path) -> None:
    lock_path = tmp_path / "account.lock"
    with account_lock(lock_path, timeout_seconds=1.0):
        assert lock_path.exists()
        with pytest.raises(TimeoutError):
            with account_lock(lock_path, timeout_seconds=0.15):
                pass

    # Re-acquiring after release must succeed
    with account_lock(lock_path, timeout_seconds=1.0):
        pass


def test_rate_limit_error_and_translation() -> None:
    from telethon.errors import AuthKeyDuplicatedError, FloodWaitError

    err = RateLimitError(42, "rate limited")
    assert isinstance(err, RuntimeError)
    assert err.retry_after == 42

    flood = FloodWaitError(request=None, capture=17)
    translated_flood = translate_telethon_error(flood)
    assert isinstance(translated_flood, RateLimitError)
    assert translated_flood.retry_after == 17

    dup = AuthKeyDuplicatedError(request=None)
    translated_dup = translate_telethon_error(dup)
    assert isinstance(translated_dup, SessionConflictError)

    wrong_sid = RuntimeError("wrong session ID received")
    assert isinstance(translate_telethon_error(wrong_sid), SessionConflictError)
