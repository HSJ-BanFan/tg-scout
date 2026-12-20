"""Command-line interface for tg-scout."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from tg_scout import reader
from tg_scout.config import resolve_paths
from tg_scout.cursors import CursorStore
from tg_scout.extract import format_output
from tg_scout.rules import RulesStore
from tg_scout.session import RateLimitError, SessionConflictError


def _configure_stdio() -> None:
    """Ensure UTF-8 output on Windows consoles without crashing on surrogates."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-scout",
        description="Read-only Telegram channels, groups, folders, and threads CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", help="Verify config, session authorization, and quotas.")
    p_status.add_argument("--format", choices=["json", "md"], default="json")

    # folders
    p_folders = sub.add_parser("folders", help="List Telegram folders with allowed chat counts.")
    p_folders.add_argument("--include-empty", action="store_true", help="Include folders with 0 allowed chats.")
    p_folders.add_argument("--format", choices=["json", "md"], default="json")

    # chats
    p_chats = sub.add_parser("chats", help="List joined allowed channels and groups.")
    p_chats.add_argument("--folder", default=None, help="Filter by folder name.")
    p_chats.add_argument("--kind", choices=["channel", "group"], default=None, help="Filter by chat kind.")
    p_chats.add_argument("--query", default=None, help="Filter by title or username substring.")
    p_chats.add_argument("--archived", action="store_true", help="Include archived chats.")
    p_chats.add_argument("--format", choices=["json", "md"], default="json")

    # topics
    p_topics = sub.add_parser("topics", help="List forum topics in an allowed supergroup.")
    p_topics.add_argument("chat", help="Target chat ID, @username, or title.")
    p_topics.add_argument("--limit", type=int, default=50)
    p_topics.add_argument("--format", choices=["json", "md"], default="json")

    # read
    p_read = sub.add_parser("read", help="Read messages from an allowed channel or group.")
    p_read.add_argument("chat", help="Target chat ID, @username, or title.")
    p_read.add_argument("--since", default=None, help="Relative window (30m, 24h, 7d, 2w) or ISO date.")
    p_read.add_argument("--until", default=None, help="Upper bound relative window or ISO date.")
    p_read.add_argument("--search", default=None, help="Server-side keyword search.")
    p_read.add_argument("--topic", type=int, default=None, help="Forum topic ID.")
    p_read.add_argument("--min-id", type=int, default=None, help="Only read messages with id > min_id.")
    p_read.add_argument("--offset-id", type=int, default=None, help="Pagination offset_id.")
    p_read.add_argument("--cursor", default=None, help="Named incremental cursor.")
    p_read.add_argument("--commit", action="store_true", help="Persist cursor progress after read.")
    p_read.add_argument("--limit", type=int, default=50)
    p_read.add_argument("--max-chars", type=int, default=24000)
    p_read.add_argument("--max-message-chars", type=int, default=2000)
    p_read.add_argument("--exclude-bots", action="store_true", help="Exclude bot and service messages.")
    p_read.add_argument("--min-views", type=int, default=None, help="Minimum view count filter.")
    p_read.add_argument("--has-media", action="store_true", help="Only include messages with media.")
    p_read.add_argument("--has-links", action="store_true", help="Only include messages with links.")
    p_read.add_argument("--drop-noise", action="store_true", help="Drop messages flagged by rules/spam detection.")
    p_read.add_argument("--ignore-rules", action="store_true", help="Bypass local rules.json filtering.")
    p_read.add_argument("--format", choices=["json", "md"], default="json")

    # digest
    p_digest = sub.add_parser("digest", help="Digest messages across all allowed chats in a folder.")
    p_digest.add_argument("--folder", required=True, help="Target Telegram folder name.")
    p_digest.add_argument("--since", default="24h", help="Relative window (default: 24h) or ISO date.")
    p_digest.add_argument("--per-chat", type=int, default=15, help="Max messages per chat.")
    p_digest.add_argument("--cursor", default=None, help="Named incremental cursor.")
    p_digest.add_argument("--commit", action="store_true", help="Persist cursor progress after digest.")
    p_digest.add_argument("--exclude-bots", action="store_true", help="Exclude bot and service messages.")
    p_digest.add_argument("--min-views", type=int, default=None, help="Minimum view count filter.")
    p_digest.add_argument("--has-media", action="store_true", help="Only include messages with media.")
    p_digest.add_argument("--has-links", action="store_true", help="Only include messages with links.")
    p_digest.add_argument("--drop-noise", action="store_true", help="Drop messages flagged by rules/spam detection.")
    p_digest.add_argument("--ignore-rules", action="store_true", help="Bypass local rules.json filtering.")
    p_digest.add_argument("--no-dedup", action="store_true", help="Disable cross-channel duplicate collapsing.")
    p_digest.add_argument("--max-chars", type=int, default=30000)
    p_digest.add_argument("--max-message-chars", type=int, default=2000)
    p_digest.add_argument("--format", choices=["json", "md"], default="json")

    # thread
    p_thread = sub.add_parser("thread", help="Read comment thread on a channel post or group message.")
    p_thread.add_argument("chat", help="Target chat ID, @username, or title.")
    p_thread.add_argument("message_id", type=int, help="Root message ID.")
    p_thread.add_argument("--limit", type=int, default=50)
    p_thread.add_argument("--max-chars", type=int, default=24000)
    p_thread.add_argument("--max-message-chars", type=int, default=2000)
    p_thread.add_argument("--format", choices=["json", "md"], default="json")

    # media
    p_media = sub.add_parser("media", help="Download media attachments for selected message IDs.")
    p_media.add_argument("chat", help="Target chat ID, @username, or title.")
    p_media.add_argument("message_ids", nargs="+", type=int, help="Message IDs to download media from.")
    p_media.add_argument("--out", required=True, help="Output directory for downloaded files.")
    p_media.add_argument("--max-mb", type=float, default=25.0, help="Maximum allowed file size in MB.")
    p_media.add_argument("--format", choices=["json", "md"], default="json")

    # cursors
    p_cursors = sub.add_parser("cursors", help="Inspect, commit, or reset named incremental cursors.")
    cursors_sub = p_cursors.add_subparsers(dest="cursors_action", required=False)

    p_cur_list = cursors_sub.add_parser("list", help="List all stored and staged pending cursors.")
    p_cur_list.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_cur_commit = cursors_sub.add_parser(
        "commit",
        help="Atomically commit staged pending watermarks for a cursor.",
    )
    p_cur_commit.add_argument("name", help="Cursor name to commit.")
    p_cur_commit.add_argument("--chat", default=None, help="Optional chat ID to commit within the cursor.")
    p_cur_commit.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_cur_reset = cursors_sub.add_parser("reset", help="Reset a cursor (all chats or one chat).")
    p_cur_reset.add_argument("name", help="Cursor name to reset.")
    p_cur_reset.add_argument("--chat", default=None, help="Optional chat ID to reset within the cursor.")
    p_cur_reset.add_argument(
        "--pending-only",
        action="store_true",
        help="Discard only staged pending watermarks without modifying committed cursors.",
    )
    p_cur_reset.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_cursors.add_argument("--format", choices=["json", "md"], default="json")

    # rules
    p_rules = sub.add_parser("rules", help="Manage local spam/noise filtering rules.")
    rules_sub = p_rules.add_subparsers(dest="rules_action", required=False)

    p_rules_show = rules_sub.add_parser("show", help="Show current rules.")
    p_rules_show.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_add_sw = rules_sub.add_parser("add-stopword", help="Add a spam stopword.")
    p_rules_add_sw.add_argument("word", help="Stopword text.")
    p_rules_add_sw.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_rm_sw = rules_sub.add_parser("rm-stopword", help="Remove a spam stopword.")
    p_rules_rm_sw.add_argument("word", help="Stopword text.")
    p_rules_rm_sw.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_add_re = rules_sub.add_parser("add-regex", help="Add a named regex rule.")
    p_rules_add_re.add_argument("name", help="Rule name.")
    p_rules_add_re.add_argument("pattern", help="Regular expression pattern.")
    p_rules_add_re.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_rm_re = rules_sub.add_parser("rm-regex", help="Remove a named regex rule.")
    p_rules_rm_re.add_argument("name", help="Rule name.")
    p_rules_rm_re.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_block_chat = rules_sub.add_parser("block-chat", help="Block a chat from digest scans.")
    p_rules_block_chat.add_argument("ref", help="Chat ID, @username, or title.")
    p_rules_block_chat.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_unblock_chat = rules_sub.add_parser("unblock-chat", help="Unblock a chat.")
    p_rules_unblock_chat.add_argument("ref", help="Chat ID, @username, or title.")
    p_rules_unblock_chat.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_block_sender = rules_sub.add_parser("block-sender", help="Flag/block a sender.")
    p_rules_block_sender.add_argument("ref", help="Sender @username or display name.")
    p_rules_block_sender.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_unblock_sender = rules_sub.add_parser("unblock-sender", help="Unblock a sender.")
    p_rules_unblock_sender.add_argument("ref", help="Sender @username or display name.")
    p_rules_unblock_sender.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules_reset = rules_sub.add_parser("reset", help="Reset all rules to defaults.")
    p_rules_reset.add_argument("--format", choices=["json", "md"], default=argparse.SUPPRESS)

    p_rules.add_argument("--format", choices=["json", "md"], default="json")

    return parser


def _handle_cursors(args: argparse.Namespace) -> dict[str, Any]:
    paths = resolve_paths()
    store = CursorStore(paths.cursors_path)
    action = args.cursors_action or "list"
    if action == "list":
        return {"kind": "cursors", "cursors": store.list_all(), "pending": store.list_pending()}
    if action == "commit":
        entries = store.commit_pending(args.name, chat_id=args.chat)
        return {
            "kind": "cursors",
            "action": "commit",
            "cursor": args.name,
            "chat_id": args.chat,
            "committed": len(entries),
            "entries": entries,
        }
    if action == "reset":
        pending_only = bool(getattr(args, "pending_only", False))
        if pending_only:
            pending_deleted = store.discard_pending(args.name, chat_id=args.chat)
            return {
                "kind": "cursors",
                "action": "reset",
                "cursor": args.name,
                "chat_id": args.chat,
                "pending_only": True,
                "deleted": pending_deleted,
                "pending_deleted": pending_deleted,
            }
        pending_deleted = store.discard_pending(args.name, chat_id=args.chat)
        deleted = store.reset(args.name, chat_id=args.chat)
        return {
            "kind": "cursors",
            "action": "reset",
            "cursor": args.name,
            "chat_id": args.chat,
            "deleted": deleted,
            "pending_deleted": pending_deleted,
        }
    raise ValueError(f"Unsupported cursors action: {action!r}")


def _handle_rules(args: argparse.Namespace) -> dict[str, Any]:
    paths = resolve_paths()
    rules_path = getattr(paths, "rules_path", None) or (Path(paths.state_dir) / "rules.json")
    store = RulesStore(rules_path)
    action = args.rules_action or "show"

    if action == "show":
        return {"kind": "rules", "action": "show", "rules": store.show()}
    if action == "add-stopword":
        changed = store.add_stopword(args.word)
        return {"kind": "rules", "action": "add-stopword", "changed": changed, "rules": store.show()}
    if action == "rm-stopword":
        changed = store.rm_stopword(args.word)
        return {"kind": "rules", "action": "rm-stopword", "changed": changed, "rules": store.show()}
    if action == "add-regex":
        changed = store.add_regex(args.name, args.pattern)
        return {"kind": "rules", "action": "add-regex", "changed": changed, "rules": store.show()}
    if action == "rm-regex":
        changed = store.rm_regex(args.name)
        return {"kind": "rules", "action": "rm-regex", "changed": changed, "rules": store.show()}
    if action == "block-chat":
        changed = store.block_chat(args.ref)
        return {"kind": "rules", "action": "block-chat", "changed": changed, "rules": store.show()}
    if action == "unblock-chat":
        changed = store.unblock_chat(args.ref)
        return {"kind": "rules", "action": "unblock-chat", "changed": changed, "rules": store.show()}
    if action == "block-sender":
        changed = store.block_sender(args.ref)
        return {"kind": "rules", "action": "block-sender", "changed": changed, "rules": store.show()}
    if action == "unblock-sender":
        changed = store.unblock_sender(args.ref)
        return {"kind": "rules", "action": "unblock-sender", "changed": changed, "rules": store.show()}
    if action == "reset":
        removed = store.reset()
        return {"kind": "rules", "action": "reset", "removed": removed, "rules": store.show()}
    raise ValueError(f"Unsupported rules action: {action!r}")


async def _dispatch_async(args: argparse.Namespace) -> dict[str, Any]:
    cmd = args.command
    if cmd == "status":
        return await reader.fetch_status()
    if cmd == "folders":
        return await reader.list_folders(include_empty=args.include_empty)
    if cmd == "chats":
        return await reader.list_chats(
            folder=args.folder,
            kind=args.kind,
            query=args.query,
            include_archived=args.archived,
        )
    if cmd == "topics":
        return await reader.list_topics(args.chat, limit=args.limit)
    if cmd == "read":
        return await reader.read_messages(
            args.chat,
            since=args.since,
            until=args.until,
            search=args.search,
            topic=args.topic,
            min_id=args.min_id,
            offset_id=args.offset_id,
            cursor=args.cursor,
            commit=args.commit,
            limit=args.limit,
            max_chars=args.max_chars,
            max_message_chars=args.max_message_chars,
            exclude_bots=args.exclude_bots,
            min_views=args.min_views,
            has_media=args.has_media,
            has_links=args.has_links,
            drop_noise=args.drop_noise,
            ignore_rules=args.ignore_rules,
        )
    if cmd == "digest":
        return await reader.digest_folder(
            args.folder,
            since=args.since,
            per_chat_limit=args.per_chat,
            cursor=args.cursor,
            commit=args.commit,
            exclude_bots=args.exclude_bots,
            min_views=args.min_views,
            has_media=args.has_media,
            has_links=args.has_links,
            drop_noise=args.drop_noise,
            ignore_rules=args.ignore_rules,
            no_dedup=args.no_dedup,
            max_chars=args.max_chars,
            max_message_chars=args.max_message_chars,
        )
    if cmd == "thread":
        return await reader.read_thread(
            args.chat,
            args.message_id,
            limit=args.limit,
            max_chars=args.max_chars,
            max_message_chars=args.max_message_chars,
        )
    if cmd == "media":
        return await reader.download_media(
            args.chat,
            args.message_ids,
            out_dir=args.out,
            max_size_mb=args.max_mb,
        )
    raise ValueError(f"Unknown command: {cmd!r}")


def _format_error(exc: Exception) -> dict[str, Any]:
    error_body: dict[str, Any] = {
        "type": type(exc).__name__,
        "message": str(exc) or type(exc).__name__,
    }
    if isinstance(exc, RateLimitError):
        error_body["retry_after"] = int(getattr(exc, "retry_after", 0) or 0)
    return {"ok": False, "error": error_body}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning process exit code."""
    _configure_stdio()
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    fmt = getattr(args, "format", "json")
    try:
        if args.command == "cursors":
            payload = _handle_cursors(args)
        elif args.command == "rules":
            payload = _handle_rules(args)
        else:
            payload = asyncio.run(_dispatch_async(args))
        output = format_output(payload, fmt=fmt)
        print(output, flush=True)
        return 0
    except (
        PermissionError,
        LookupError,
        RateLimitError,
        SessionConflictError,
        ValueError,
        FileNotFoundError,
        RuntimeError,
        TimeoutError,
    ) as exc:
        print(json.dumps(_format_error(exc), ensure_ascii=False), file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        print(json.dumps(_format_error(exc), ensure_ascii=False), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
