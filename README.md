# tg-scout

Strictly **read-only** Python CLI (`tg-scout`) for AI agents and developers to inspect subscribed Telegram channels, groups, forum topics, and discussion threads while unconditionally blocking private 1-on-1 DMs and bot chats.

## Features

- **Strictly Read-Only MTProto Client**: Opens your local Telethon `.session` SQLite database in read-only URI mode (`?mode=ro`) into an in-memory `MemorySession` (`receive_updates=False`). Zero write, send, join, or folder-mutation APIs are imported or called.
- **Hard Privacy Gate**: Unconditionally blocks `private` DMs and `bot` chats across `folders`, `chats`, `topics`, `read`, `digest`, `thread`, and `media`.
- **Direct Message Permalinks (`url`)**: Every normalized item includes `https://t.me/<username>/<id>` or `https://t.me/c/<entity_id>/<id>`.
- **Album / Media-Group Merging (`grouped_id`)**: Multi-photo/document Telegram albums sharing a `grouped_id` merge into one logical item (`grouped_msg_ids`, `media_items`), and `--cursor --commit` advances past `max(grouped_msg_ids)`.
- **Cross-Channel Digest Deduplication (`also_in`)**: `digest` strips trailing `@channel` / `t.me/...` signatures and folds exact or near-duplicate reposts (character trigram Jaccard similarity `>= 0.82`) onto the highest-engagement source (`--no-dedup` disables).
- **Non-Destructive Noise Flagging & Rules (`noise_flags`, `--drop-noise`)**: Normalizes text (NFKC + zero-width + separator/CJK-space de-obfuscation) to flag `multi_bot_mention`, `empty_message`, `blocked_sender`, `stopword:<word>`, or `regex:<name>` without hiding messages unless `--drop-noise` is passed.
- **Named Incremental Cursors with Atomic Staged Commit**: Per-agent cursors (`--cursor <name>`) read oldest-to-newest (`reverse=True`), automatically stage monotonic pending watermarks (`cursors_pending.json`) without mutating committed cursors, and promote all staged chats atomically via `tg-scout cursors commit <name>` (zero extra Telegram requests) or inline via `--commit`.
- **Context-Budget Guardrails**: Enforces `--limit`, `--max-message-chars`, and `--max-chars` serialization caps with `next_offset_id` / `next_min_id` pagination.

## Installation (Windows / macOS / Linux)

Requires Python `>=3.12` and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/HSJ-BanFan/tg-scout.git
cd tg-scout
uv sync --dev
uv tool install -e .
```

## Setup & Configuration

### Option A: Standalone Setup (Recommended for Most Users)

1. Get your `api_id` and `api_hash` from [my.telegram.org](https://my.telegram.org).
2. Run the interactive one-time login helper to create `~/.config/tg-scout/config.json` and `~/.config/tg-scout/user_session.session`:

```bash
uv run python scripts/login.py
```

Or copy `config.example.json` to `~/.config/tg-scout/config.json` and point `TG_SCOUT_SESSION` to an existing Telethon `.session` file.

### Option B: Automatic AstrBot Forwarder Reuse

If `~/.config/tg-scout/` does not exist yet and you already use `astrbot_plugin_telegram_forwarder` under `~/.astrbot/`, `tg-scout` automatically detects `~/.astrbot/data/config/astrbot_plugin_telegram_forwarder_config.json` and `~/.astrbot/data/plugin_data/astrbot_plugin_telegram_forwarder/user_session.session` in read-only mode.

### Environment Overrides & State Directory

| Variable | Resolution Priority / Default | Purpose |
| --- | --- | --- |
| `TG_SCOUT_CONFIG` | Env -> `~/.config/tg-scout/config.json` -> `~/.astrbot/...` | Config JSON (`api_id`, `api_hash`, optional `proxy_config` / `proxy`) |
| `TG_SCOUT_SESSION` | Env -> `~/.config/tg-scout/user_session.session` -> `~/.astrbot/...` | Telethon SQLite `.session` opened with `?mode=ro` |
| `TG_SCOUT_PROXY` | Nonempty env -> config `proxy_config` -> config `proxy` -> direct | Explicit proxy URL for tg-scout, with authentication redacted in diagnostics |
| `TG_SCOUT_STATE_DIR` | Windows: `%LOCALAPPDATA%\tg-scout`<br>macOS/Linux: `~/.local/state/tg-scout` | Local state (`account.lock`, `cursors.json`, `cursors_pending.json`, `rules.json`, `dialogs_cache.json`) |

Set `TG_SCOUT_PROXY` on tg-scout invocation processes to route the existing configuration and read-only session through an explicitly chosen proxy. It uses the same URL parser as the config `proxy` field, including HTTP and SOCKS URLs with a host and port. A valid override takes precedence over both config proxy fields; the API configuration is still required.

An unset, empty, or whitespace-only value preserves the existing config proxy behavior. A nonempty invalid value fails before configuration contents, sessions, or network connections are read, with an error that does not include the URL or proxy credentials. Ambient `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` are ignored. Windows installations include Telethon’s native asynchronous `python-socks` backend.

## Commands

All commands and subcommands also accept `-h` or `--help`.

- `tg-scout status [--format json|md]` — Verify config, redacted proxy mode, and session authorization.
- `tg-scout folders [--include-empty] [--format json|md]` — List Telegram folders with allowed channel/group counts.
- `tg-scout chats [--folder <name>] [--kind channel|group] [--query <text>] [--archived] [--format json|md]` — List allowed channels and groups (with `blocked_by_rule`).
- `tg-scout topics <chat> [--limit 50] [--format json|md]` — List forum topics for a forum supergroup.
- `tg-scout read <chat> [--since 24h] [--until <time>] [--search <kw>] [--topic <id>] [--cursor <name>] [--commit] [--limit 50] [--max-chars 24000] [--max-message-chars 2000] [--exclude-bots] [--min-views N] [--has-media] [--has-links] [--min-id ID] [--offset-id ID] [--drop-noise] [--ignore-rules] [--format json|md]` — Read messages from an allowed channel or group.
- `tg-scout digest --folder <name> [--since 24h] [--per-chat 15] [--cursor <name>] [--commit] [--exclude-bots] [--min-views N] [--has-media] [--has-links] [--max-chars 30000] [--max-message-chars 2000] [--drop-noise] [--ignore-rules] [--no-dedup] [--format json|md]` — Digest messages across all allowed chats in a folder.
- `tg-scout thread <chat> <message_id> [--limit 50] [--max-chars 24000] [--max-message-chars 2000] [--format json|md]` — Read discussion comments or replies for a message.
- `tg-scout media <chat> <message_ids...> --out <dir> [--max-mb 25] [--format json|md]` — Download selected media attachments safely.
- `tg-scout cursors [list|commit <name> [--chat <chat>]|reset <name> [--chat <chat>] [--pending-only]] [--format json|md]` — Inspect, atomically commit staged pending watermarks, or reset named incremental cursors.
- `tg-scout rules [show|add-stopword <word>|rm-stopword <word>|add-regex <name> <pattern>|rm-regex <name>|block-chat <ref>|unblock-chat <ref>|block-sender <ref>|unblock-sender <ref>|reset] [--format json|md]` — Manage local noise-filtering and block rules (`rules.json`).

Non-search reads with `--cursor` start oldest-first, including the first page of a new cursor. Searches do not stage pending watermarks. Inline `--commit` and staged commits preserve newer committed IDs; use `cursors reset` when you intentionally want to start over.

Cursor mutations share a local `cursors.json.lock`. `cursors commit` advances all selected chats in one atomic replacement of `cursors.json`, then separately clears their pending entries. If that cleanup fails, the command reports an error even though committed IDs have advanced; retry the same commit safely to clear stale pending entries without rewriting committed IDs or timestamps. This is not a transaction across both files or a guarantee against power loss.

## Agent Skill (`skill/SKILL.md`)

The canonical agent skill lives inside this repository at `skill/SKILL.md` and is **not** installed globally by default. Use the opt-in sync helpers when you are ready to expose it to Claude Code (`~/.claude/skills/`), Codex (`~/.codex/skills/`), or Antigravity/Agents (`~/.agents/skills/`):

**Windows (PowerShell):**
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-skill.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File .\scripts\install-skill.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\install-skill.ps1 -Uninstall
```

**macOS / Linux (Bash):**
```bash
bash ./scripts/install-skill.sh --dry-run
bash ./scripts/install-skill.sh
bash ./scripts/install-skill.sh --uninstall
```

## Privacy & Safety Guarantees

1. **Read-Only Session**: Opens `.session` with `?mode=ro` into `MemorySession` (`receive_updates=False`, preloading cached `entities`) and executes zero Telegram write/send/join APIs.
2. **Hard Privacy Gate**: Unconditionally blocks `private` DMs and `bot` chats across all commands.
3. **Fail-Closed Deterministic Proxy**: Invalid `proxy_config` or `proxy` URL values raise an error rather than falling back to direct connections, and ambient `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` environment variables are ignored.
4. **Concurrent Session Warning**: `account.lock` (`msvcrt` on Windows / `fcntl` on POSIX) serializes concurrent `tg-scout` invocations, **but cannot lock against another live process** (such as an active AstrBot instance) sharing the same `auth_key`. Simultaneous MTProto traffic on one `auth_key` can trigger `AuthKeyDuplicatedError` / `wrong session ID` (`SessionConflictError`). Stop the other client or use a dedicated `TG_SCOUT_SESSION` file.
5. **No Secret Leakage**: `api_id`, `api_hash`, phone numbers, session keys, and proxy credentials are never printed or logged.

## License

[MIT](LICENSE)
