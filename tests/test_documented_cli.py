from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from tg_scout.cli import _build_parser


ROOT = Path(__file__).resolve().parents[1]
OPTION = re.compile(r"(?<![\w-])--?[a-zA-Z][\w-]*")


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return {
        name: child
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }


def _parser_reference(parser: argparse.ArgumentParser) -> tuple[set[str], set[str]]:
    """Collect the options and nested actions covered by one command summary."""
    options = {option for action in parser._actions for option in action.option_strings}
    nested_commands = set()
    for name, child in _subcommands(parser).items():
        child_options, child_commands = _parser_reference(child)
        options.update(child_options)
        nested_commands.add(name)
        nested_commands.update(child_commands)
    return options, nested_commands


def _documented_reference(path: Path, heading: str) -> dict[str, tuple[set[str], set[str]]]:
    _, separator, section = path.read_text(encoding="utf-8").partition(f"## {heading}\n")
    assert separator, f"{path.name}: missing {heading} section"
    section = re.split(r"^## ", section, maxsplit=1, flags=re.MULTILINE)[0]
    common = re.search(
        r"^All commands and subcommands also accept (.*)\.$", section, re.MULTILINE
    )
    common_options = set(OPTION.findall(common[1])) if common else set()
    usages = re.findall(
        r"^(?:-\s+`)?tg-scout ([^\s`]+)([^\n`]*)", section, re.MULTILINE
    )
    assert usages, f"{path.name}: no command summaries in {heading}"

    reference = {}
    for command, usage in usages:
        assert command not in reference, f"{path.name}: duplicate tg-scout {command} summary"
        options = common_options | set(OPTION.findall(usage))
        without_option_groups = re.sub(r"\[--?[^\[\]]*\]", "", usage)
        nested_commands = set(
            re.findall(r"(?:\[|\|)([^\s|\[\]<>`]+)(?=[\s|\]])", without_option_groups)
        )
        reference[command] = options, nested_commands
    return reference


@pytest.mark.parametrize(
    "document, heading", [("README.md", "Commands"), ("skill/SKILL.md", "CLI Reference")]
)
def test_cli_reference_matches_parser(document: str, heading: str) -> None:
    commands = _subcommands(_build_parser())
    documented = _documented_reference(ROOT / document, heading)
    assert documented.keys() == commands.keys(), (
        f"{document}: missing commands={sorted(commands.keys() - documented.keys())}, "
        f"unknown commands={sorted(documented.keys() - commands.keys())}"
    )

    mismatches = []
    for command, parser in commands.items():
        parser_options, parser_nested = _parser_reference(parser)
        documented_options, documented_nested = documented[command]
        for kind, expected, actual in (
            ("options", parser_options, documented_options),
            ("subcommands", parser_nested, documented_nested),
        ):
            missing = sorted(expected - actual)
            unknown = sorted(actual - expected)
            if missing or unknown:
                mismatches.append(
                    f"tg-scout {command}: {kind} missing={missing}, unknown={unknown}"
                )
    assert not mismatches, f"{document}: CLI reference drift\n" + "\n".join(mismatches)
