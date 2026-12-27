from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tg_scout.rules import RulesStore, detect_noise_flags


@pytest.fixture
def rules_cli(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    launcher = Path(sys.executable).with_name(
        "tg-scout.exe" if os.name == "nt" else "tg-scout"
    )
    assert launcher.is_file(), "Install the project's CLI with uv sync --locked --dev"
    env = {
        **os.environ,
        "TG_SCOUT_STATE_DIR": str(tmp_path),
        "TG_SCOUT_CONFIG": str(tmp_path / "absent-config.json"),
        "TG_SCOUT_SESSION": str(tmp_path / "absent.session"),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    path = tmp_path / "rules.json"

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        command = [str(launcher), "rules", "--format", "json", *args]
        before = path.read_bytes() if path.exists() else None
        with subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        ) as process:
            stdout, stderr = process.communicate(timeout=30)
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        after = path.read_bytes() if path.exists() else None
        print(json.dumps({
            "command": command,
            "pid": process.pid,
            "exit_code": result.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "before_sha256": hashlib.sha256(before).hexdigest() if before is not None else None,
            "after_sha256": hashlib.sha256(after).hexdigest() if after is not None else None,
        }))
        return result

    return run


def _success(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return json.loads(result.stdout)


def _error(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode != 0, result.stdout
    assert result.stdout == ""
    error = json.loads(result.stderr)
    assert error["ok"] is False
    assert error["error"]["type"] == "ValueError"
    assert error["error"]["message"]
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "original, equivalent, removal",
    [
        ("ＡＩ　招聘", "AI 招聘", "ai 招聘"),
        ("ＡＩ招聘", "AI招聘", "ai招聘"),
        ("ｶﾀｶﾅ", "カタカナ", "カタカナ"),
        ("Straße", "STRASSE", "strasse"),
        ("FREE BTC", "free btc", "free btc"),
        ("１８", "18", "18"),
        ("①", "1", "1"),
        ("ﬃ", "ffi", "ffi"),
        ("AI\u200b招聘", "AI招聘", "ai招聘"),
        ("AI\u2060招聘", "AI招聘", "ai招聘"),
        ("AI\ufeff招聘", "AI招聘", "ai招聘"),
        ("水\u00ad果机", "水果机", "水果机"),
        ("水 果 机", "水果机", "水果机"),
        ("水/果/机", "水果机", "水果机"),
        ("A•B・C", "ABC", "abc"),
        ("水/果.机", "水 果 机", "水果机"),
    ],
)
def test_equivalent_stopwords_across_cli_processes(
    tmp_path: Path, rules_cli: Callable, original: str, equivalent: str, removal: str,
) -> None:
    path = tmp_path / "rules.json"
    added = _success(rules_cli("add-stopword", original))
    assert added["changed"] is True
    assert added["rules"]["stopwords"] == [original]
    persisted = path.read_bytes()
    assert original in persisted.decode("utf-8")

    assert _success(rules_cli("add-stopword", original))["changed"] is False
    assert path.read_bytes() == persisted
    assert _success(rules_cli("add-stopword", equivalent))["changed"] is False
    assert path.read_bytes() == persisted
    shown = _success(rules_cli("show"))["rules"]
    assert shown["stopwords"] == [original]
    assert shown == json.loads(persisted)
    for text in (original, equivalent):
        assert detect_noise_flags({"text": text}, shown) == [f"stopword:{original}"]

    removed = _success(rules_cli("rm-stopword", removal))
    assert removed["changed"] is True
    assert removed["rules"]["stopwords"] == []
    assert detect_noise_flags({"text": equivalent}, removed["rules"]) == []
    persisted = path.read_bytes()
    assert _success(rules_cli("rm-stopword", original))["changed"] is False
    assert path.read_bytes() == persisted


@pytest.mark.parametrize(
    "first, second", [("AI 招聘", "AI招聘"), ("free btc", "freebtc")],
)
def test_non_equivalent_stopwords_remain_distinct(
    rules_cli: Callable, first: str, second: str,
) -> None:
    assert _success(rules_cli("add-stopword", first))["changed"] is True
    assert _success(rules_cli("add-stopword", second))["changed"] is True
    rules = _success(rules_cli("show"))["rules"]
    assert rules["stopwords"] == [first, second]
    for text in (first, second):
        assert detect_noise_flags({"text": text}, rules) == [f"stopword:{text}"]
    remaining = _success(rules_cli("rm-stopword", first))["rules"]
    assert remaining["stopwords"] == [second]
    assert detect_noise_flags({"text": second}, remaining) == [f"stopword:{second}"]


@pytest.mark.parametrize("action", ["add-stopword", "rm-stopword"])
@pytest.mark.parametrize("existing", [False, True], ids=["absent", "existing"])
@pytest.mark.parametrize(
    "word", [
        "", " \t\n　", "\u200b", "\u2060", "\ufeff",
        "\u200b\u200c\u2060\ufeff", "\u00ad", "\u00ad\u00ad", " \u200b \u00ad\t",
    ],
)
def test_empty_semantic_key_is_rejected_without_writing(
    tmp_path: Path, rules_cli: Callable, action: str, existing: bool, word: str,
) -> None:
    path = tmp_path / "rules.json"
    before = b'{"stopwords": ["keep"], "multi_bot_threshold": 3}\n' if existing else None
    if before is not None:
        path.write_bytes(before)
    _error(rules_cli(action, word))
    assert (path.read_bytes() if path.exists() else None) == before
    assert not path.with_suffix(".json.tmp").exists()


@pytest.mark.parametrize(
    "equivalents", [
        ["ＡＩ　招聘", "AI 招聘", "ai 招聘", "AI\u2060 招聘"],
        ["AI 招聘", "ＡＩ　招聘", "ai 招聘", "AI\u2060 招聘"],
        ["ai 招聘", "ＡＩ　招聘", "AI 招聘", "AI\u2060 招聘"],
        ["AI\u2060 招聘", "ＡＩ　招聘", "AI 招聘", "ai 招聘"],
    ], ids=["fullwidth-first", "ascii-first", "lowercase-first", "invisible-first"],
)
def test_legacy_rules_preserve_spelling_and_only_remove_target_equivalents(
    tmp_path: Path, rules_cli: Callable, equivalents: list[str],
) -> None:
    path = tmp_path / "rules.json"
    retained = ["AI招聘", "free btc", "freebtc", "水 果 机", "水果机", "\u2060", "\u00ad"]
    fixture = {
        "stopwords": [*equivalents, equivalents[0], *retained],
        "regex": [
            {"name": "legacy_bad", "pattern": "("},
            {"name": "promo", "pattern": "免费领.*福利"},
        ],
        "blocked_chats": ["-100555", "@keep_chat"],
        "blocked_senders": ["@keep_sender", "999001"],
        "multi_bot_threshold": 3,
    }
    before = (json.dumps(fixture, ensure_ascii=False, indent=4) + "\n").encode("utf-8")
    path.write_bytes(before)
    shown = _success(rules_cli("show"))["rules"]
    assert shown == fixture
    assert path.read_bytes() == before
    for _ in range(2):
        assert detect_noise_flags({"text": "AI 招聘 免费领100元福利"}, shown) == [
            f"stopword:{equivalents[0]}", "regex:promo",
        ]
    assert path.read_bytes() == before
    assert _success(rules_cli("add-stopword", "ai 招聘"))["changed"] is False
    assert path.read_bytes() == before

    removed = _success(rules_cli("rm-stopword", "aI \u2060招聘"))
    assert removed["changed"] is True
    expected = {**fixture, "stopwords": retained}
    assert removed["rules"] == expected
    assert _success(rules_cli("show"))["rules"] == expected
    assert RulesStore(path).load() == expected
    assert detect_noise_flags({"text": "AI 招聘"}, expected) == []
    assert detect_noise_flags({"text": "水果机 免费领100元福利"}, expected) == [
        "stopword:水 果 机", "regex:promo",
    ]


def test_exact_and_missing_stopword_removal(tmp_path: Path, rules_cli: Callable) -> None:
    path = tmp_path / "rules.json"
    assert _success(rules_cli("rm-stopword", "missing"))["changed"] is False
    assert not path.exists()
    assert _success(rules_cli("add-stopword", "水果机"))["changed"] is True
    removed = _success(rules_cli("rm-stopword", "水果机"))
    assert removed["changed"] is True
    assert removed["rules"]["stopwords"] == []
    before = path.read_bytes()
    assert _success(rules_cli("rm-stopword", "missing"))["changed"] is False
    assert path.read_bytes() == before


def test_valid_regex_and_invalid_regex_protection(tmp_path: Path, rules_cli: Callable) -> None:
    path = tmp_path / "rules.json"
    assert _success(rules_cli("add-stopword", "水果机"))["changed"] is True
    added = _success(rules_cli("add-regex", "promo", "免费领.*福利"))
    assert added["changed"] is True
    before = path.read_bytes()
    _error(rules_cli("add-regex", "broken", "("))
    assert path.read_bytes() == before
    shown = _success(rules_cli("show"))["rules"]
    assert shown == added["rules"]
    assert detect_noise_flags({"text": "水/果/机 免费领100元福利"}, shown) == [
        "stopword:水果机", "regex:promo",
    ]


def test_invalid_regex_does_not_create_rules(tmp_path: Path, rules_cli: Callable) -> None:
    _error(rules_cli("add-regex", "broken", "("))
    assert not (tmp_path / "rules.json").exists()
