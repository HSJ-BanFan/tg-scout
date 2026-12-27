# Issue 13 stopword normalization evidence

The fix makes add, remove, and emitted flags use the existing matching identity while retaining original stopword spellings. All verification uses synthetic local state and the installed `tg-scout` entry point.

Base: `c271d8da8640d9bad35de3898cd9e4041696c3f4`. The regression-only commit is `5c91b6645cb3a408a4f37d14e50f46d1c889f306`; its production code is identical to the base. The PR body records the exact final head.

Runtime: Windows, CPython 3.12.14, the locked editable `tg-scout 0.1.0` package. Imports resolve to this isolated worktree. The virtual environment and all state live in `D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb`.

## Exact test commands and results

These PowerShell commands use forward-slash Windows paths equivalent to the backslash paths in the recorded runs. JUnit options only retain stdout, stderr, PIDs, and before/after file hashes for passing CLI cases.

```powershell
$env:UV_PROJECT_ENVIRONMENT = 'D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb/.venv'
uv sync --locked --dev --python 3.12
# Base, before adding regressions: exit 0, 126 passed.
uv run --locked python -B -m pytest tests -q -p no:cacheprovider --basetemp 'D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb/baseline-pytest'
# Regression-only commit: exit 1, 49 failed, 12 passed.
uv run --locked python -B -m pytest tests/test_stopword_normalization.py -q -p no:cacheprovider --tb=short --basetemp 'D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb/before-regressions'
# Fixed production code: exit 0, 187 passed, including all 61 new cases.
$env:PYTHONUTF8 = '1'
uv run --locked python -B -m pytest tests -q -p no:cacheprovider --basetemp 'D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb/after-pytest' --junitxml 'D:/02_Dev/Temp/tg-scout-issue13-20261227-4a8cd7bb/after-junit.xml' -o junit_logging=all
```

The full run follows `.github/workflows/offline-tests.yml`. The JUnit report contains 187 tests, zero failures, and zero errors. The new cases launch 165 separate CLI processes, with 127 successful commands and 38 expected validation failures. To print every exact argument, exit code, output, and file hash on another checkout, run the committed [regressions](../../tests/test_stopword_normalization.py) with `-s` and a fresh `--basetemp`.

The decisive before failure is `E assert True is False` in `test_equivalent_stopwords_across_cli_processes`. Legacy duplicate detection also reports `Left contains 3 more items`. Those same assertions pass after the fix.

## Actual CLI before and after

With a fresh `TG_SCOUT_STATE_DIR` and absent `TG_SCOUT_CONFIG` and `TG_SCOUT_SESSION` paths, the following commands each launch a new process. The installed executable is `<UV_PROJECT_ENVIRONMENT>/Scripts/tg-scout.exe`; `uv run --locked tg-scout` selects that entry point.

```text
tg-scout rules --format json add-stopword 'ＡＩ　招聘'
tg-scout rules --format json add-stopword 'AI 招聘'
tg-scout rules --format json rm-stopword 'ai 招聘'
tg-scout rules --format json show
```

All four exit 0. Before, the second add returns `changed:true` and stores both spellings; removal leaves `ＡＩ　招聘`. After, the second add returns `changed:false` and retains only `ＡＩ　招聘`; removal leaves `stopwords:[]`, confirmed by the next `show` process.

The actual second-add stdout before and after, followed by the fixed removal stdout, is:

```json
{"kind":"rules","action":"add-stopword","changed":true,"rules":{"stopwords":["ＡＩ　招聘","AI 招聘"],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
{"kind":"rules","action":"add-stopword","changed":false,"rules":{"stopwords":["ＡＩ　招聘"],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
{"kind":"rules","action":"rm-stopword","changed":true,"rules":{"stopwords":[],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
```

After the first and equivalent adds, the exact `rules.json` SHA-256 is `109a1cd05c0ecf77b719d1b47758a2f6b38d8ac9c63b168f0a4eec99e8816db6` both times. The original fullwidth spelling remains readable in the file and CLI JSON.

For an exact U+200B argument, `add-stopword` exits 1, emits no stdout, and creates no `rules.json`. Its stderr is:

```json
{"ok": false, "error": {"type": "ValueError", "message": "Stopword must not be empty"}}
```

`add-regex broken '('` exits 1 with a structured `ValueError` and no traceback. The exact file SHA-256 before and after is `70d0a719a408dcf82ed674b1eec04b595ea379e17ab3301ad1dbf4cdb10dd1ce`. Valid regex matching and safe skipping of a legacy invalid regex pass in the same suite.

## Regression contract and persistence impact

- Sixteen equivalent spelling cases cover fullwidth and halfwidth forms, casefold, NFKC digits and compatibility characters, U+200B, U+2060, U+FEFF, U+00AD, CJK spacing, and separator obfuscation. Each verifies exact and equivalent duplicate adds, original spelling, fresh-process show, synthetic detection, equivalent removal, and missing removal.
- `AI 招聘` versus `AI招聘` and `free btc` versus `freebtc` remain separately stored and matched.
- Thirty-six cases reject empty, whitespace, Cf, and soft-hyphen inputs for both add and remove, with absent and existing files. They verify structured nonzero failures and unchanged bytes or absence.
- Four legacy ordering cases retain every old-schema field and entry on show and no-op add. Detection emits one flag using the first matching stored spelling. Removing a semantic rule deletes all its equivalents and retains unrelated stopwords, inactive invisible legacy entries, regex rules, blocked chats, blocked senders, and the threshold.
- Exact removal, missing removal without file creation or byte changes, valid regex, and invalid regex protection remain covered. Detection checks call the real `detect_noise_flags` on synthetic messages and CLI-persisted rules.

The change is a two-way code change with a local stopword blast radius. The JSON schema and matching grammar remain unchanged. Legacy lists are not migrated on read or equivalent add. An explicit remove now deletes all spellings of that semantic rule; reverting code cannot reconstruct entries a user explicitly removed.
