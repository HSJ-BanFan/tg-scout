"""Configuration and path resolution for tg-scout."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import socks


def _standard_config_dir() -> Path:
    return Path.home() / ".config" / "tg-scout"


def _astrbot_config_path() -> Path:
    return (
        Path.home()
        / ".astrbot"
        / "data"
        / "config"
        / "astrbot_plugin_telegram_forwarder_config.json"
    )


def _astrbot_session_path() -> Path:
    return (
        Path.home()
        / ".astrbot"
        / "data"
        / "plugin_data"
        / "astrbot_plugin_telegram_forwarder"
        / "user_session.session"
    )


@dataclass(frozen=True, slots=True)
class AppPaths:
    """Resolved filesystem paths used by tg-scout."""

    config_path: Path
    session_path: Path
    state_dir: Path
    lock_path: Path
    cursors_path: Path
    rules_path: Path | None = None

    def __post_init__(self) -> None:
        if self.rules_path is None:
            object.__setattr__(self, "rules_path", self.state_dir / "rules.json")


@dataclass(frozen=True, slots=True)
class LoadedConfig:
    """Parsed Telegram API and proxy settings with redacted diagnostics."""

    api_id: int = field(repr=False)
    api_hash: str = field(repr=False)
    proxy: tuple[Any, ...] | None = field(repr=False)
    proxy_redacted: str

    def __repr__(self) -> str:
        return (
            "LoadedConfig("
            f"api_id=***, api_hash=***, proxy_redacted={self.proxy_redacted!r})"
        )


def resolve_paths() -> AppPaths:
    """Resolve config, session, and state paths across platforms with env overrides."""
    config_env = os.environ.get("TG_SCOUT_CONFIG", "").strip()
    session_env = os.environ.get("TG_SCOUT_SESSION", "").strip()
    state_env = os.environ.get("TG_SCOUT_STATE_DIR", "").strip()

    std_dir = _standard_config_dir()
    std_cfg = std_dir / "config.json"
    std_sess = std_dir / "user_session.session"
    astr_cfg = _astrbot_config_path()
    astr_sess = _astrbot_session_path()

    if config_env:
        config_path = Path(config_env).expanduser()
    elif std_cfg.exists():
        config_path = std_cfg
    elif astr_cfg.exists():
        config_path = astr_cfg
    else:
        config_path = std_cfg

    if session_env:
        session_path = Path(session_env).expanduser()
    elif std_sess.exists():
        session_path = std_sess
    elif astr_sess.exists():
        session_path = astr_sess
    else:
        session_path = std_sess

    if state_env:
        state_dir = Path(state_env).expanduser()
    elif sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base_dir = (
            Path(local_appdata)
            if local_appdata
            else Path.home() / "AppData" / "Local"
        )
        state_dir = base_dir / "tg-scout"
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        base_dir = (
            Path(xdg_state).expanduser()
            if xdg_state
            else Path.home() / ".local" / "state"
        )
        state_dir = base_dir / "tg-scout"

    return AppPaths(
        config_path=config_path,
        session_path=session_path,
        state_dir=state_dir,
        lock_path=state_dir / "account.lock",
        cursors_path=state_dir / "cursors.json",
        rules_path=state_dir / "rules.json",
    )


def _parse_proxy_config(proxy_config: object) -> tuple[tuple[Any, ...] | None, str]:
    """Parse structured proxy_config dict. Returns (proxy_tuple, redacted_str)."""
    if not isinstance(proxy_config, dict):
        raise ValueError("proxy_config must be an object")

    protocol = str(proxy_config.get("protocol") or "").strip().lower()
    host = str(proxy_config.get("host") or "").strip()
    username = str(proxy_config.get("username") or "") or None
    password = str(proxy_config.get("password") or "") or None

    raw_port = proxy_config.get("port")
    if isinstance(raw_port, bool) or (
        isinstance(raw_port, float) and not raw_port.is_integer()
    ):
        raise ValueError("Proxy port must be an integer")
    try:
        port = int(raw_port or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("Proxy port must be an integer") from exc

    # All-empty structured config is treated as direct connection (no proxy).
    if not host and not port and not username and not password:
        return None, "direct"

    if protocol not in {"http", "socks4", "socks5"}:
        raise ValueError("Proxy protocol must be http, socks4, or socks5")
    if not host:
        raise ValueError("Proxy host must not be empty")
    if not 1 <= port <= 65535:
        raise ValueError("Proxy port must be between 1 and 65535")

    if protocol == "socks4":
        if password:
            raise ValueError("socks4 does not support password authentication")
    elif bool(username) != bool(password):
        raise ValueError("Proxy username and password must both be provided")
    if password and not username:
        raise ValueError("Proxy password requires a username")

    proxy_type = {
        "http": socks.HTTP,
        "socks4": socks.SOCKS4,
        "socks5": socks.SOCKS5,
    }[protocol]

    auth_label = "***@" if (username or password) else ""
    redacted = f"{protocol}://{auth_label}{host}:{port}"

    if username and password:
        return (proxy_type, host, port, True, username, password), redacted
    if proxy_type == socks.SOCKS4 and username:
        return (proxy_type, host, port, True, username), redacted
    return (proxy_type, host, port), redacted


def _parse_proxy_url(proxy_url: object) -> tuple[tuple[Any, ...] | None, str]:
    """Parse legacy proxy URL string fail-closed. Returns (proxy_tuple, redacted_str)."""
    if not isinstance(proxy_url, str):
        raise ValueError("Proxy URL must be a string")
    raw = proxy_url.strip()
    if not raw:
        return None, "direct"

    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        proxy_type = socks.HTTP
    elif scheme in {"socks4", "socks4a"}:
        proxy_type = socks.SOCKS4
    elif scheme in {"socks5", "socks5h"}:
        proxy_type = socks.SOCKS5
    else:
        raise ValueError("Proxy URL scheme must be http, https, socks4(a), or socks5(h)")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Proxy URL contains an invalid port") from exc

    if not parsed.hostname or port is None:
        raise ValueError("Proxy URL must include host and port")
    if not 1 <= port <= 65535:
        raise ValueError("Proxy port must be between 1 and 65535")

    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    if username == "":
        username = None
    if password == "":
        password = None

    if proxy_type == socks.SOCKS4:
        if password:
            raise ValueError("socks4 does not support password authentication")
    elif bool(username) != bool(password):
        raise ValueError("Proxy username and password must both be provided")
    if password and not username:
        raise ValueError("Proxy password requires a username")

    auth_label = "***@" if (username or password) else ""
    redacted = f"{scheme}://{auth_label}{parsed.hostname}:{port}"

    if username and password:
        return (proxy_type, parsed.hostname, port, True, username, password), redacted
    if proxy_type == socks.SOCKS4 and username:
        return (proxy_type, parsed.hostname, port, True, username), redacted
    return (proxy_type, parsed.hostname, port), redacted


def load_config(config_path: Path) -> LoadedConfig:
    """Load and validate Telegram API credentials and fail-closed proxy settings."""
    raw_proxy_override = os.environ.get("TG_SCOUT_PROXY", "").strip()
    proxy_override: tuple[tuple[Any, ...] | None, str] | None = None
    if raw_proxy_override:
        try:
            proxy_override = _parse_proxy_url(raw_proxy_override)
        except ValueError:
            raise ValueError(
                "Invalid TG_SCOUT_PROXY: expected a proxy URL with a supported scheme, host and port"
            ) from None

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in config file: {path}") from exc

    if not isinstance(data, dict):
        raise ValueError("Config file root must be a JSON object")

    raw_api_id = data.get("api_id")
    if isinstance(raw_api_id, bool) or raw_api_id is None:
        raise ValueError("Config is missing a valid integer api_id")
    if isinstance(raw_api_id, float) and not raw_api_id.is_integer():
        raise ValueError("Config api_id must be an integer")
    try:
        api_id = int(raw_api_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Config api_id must be an integer") from exc
    if api_id <= 0:
        raise ValueError("Config api_id must be positive")

    raw_api_hash = data.get("api_hash")
    if not isinstance(raw_api_hash, str) or not raw_api_hash.strip():
        raise ValueError("Config is missing a non-empty api_hash")
    api_hash = raw_api_hash.strip()

    proxy_config = data.get("proxy_config")
    proxy_url = data.get("proxy")

    proxy_tuple: tuple[Any, ...] | None = None
    proxy_redacted = "direct"

    if proxy_override is not None:
        proxy_tuple, proxy_redacted = proxy_override
    elif proxy_config is not None:
        if not isinstance(proxy_config, dict):
            raise ValueError("proxy_config must be a JSON object")
        proxy_tuple, proxy_redacted = _parse_proxy_config(proxy_config)
        if proxy_tuple is None and proxy_url is not None:
            proxy_tuple, proxy_redacted = _parse_proxy_url(proxy_url)
    elif proxy_url is not None:
        proxy_tuple, proxy_redacted = _parse_proxy_url(proxy_url)

    return LoadedConfig(
        api_id=api_id,
        api_hash=api_hash,
        proxy=proxy_tuple,
        proxy_redacted=proxy_redacted,
    )
