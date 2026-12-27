# Issue 13 stopword normalization evidence

The fix makes add, remove, and emitted flags use the existing matching identity while retaining original stopword spellings. All verification uses synthetic local state and the installed `tg-scout` entry point.

Base: `c271d8da8640d9bad35de3898cd9e4041696c3f4`. The regression-only commit is `5c91b6645cb3a408a4f37d14e50f46d1c889f306`; its production code is identical to the base. The PR body records the exact final head.

Recorded runtime: Windows, CPython 3.12.14, and the locked editable `tg-scout 0.1.0` package. The replay below binds imports to a separate checkout at each selected revision. Its environment, logs, and synthetic state live under `$proofRoot`, created with the operating system's temporary-directory API.

## Exact test commands and results

Run this PowerShell script from a checkout of the PR head. It creates an independent clone and preserves the source checkout. Paths come from the operating system instead of a machine-specific drive or home directory. JUnit logging retains every CLI argument, PID, output, exit code, and before/after file hash.

```powershell
$head = (git rev-parse HEAD).Trim()
$proofRoot = Join-Path ([IO.Path]::GetTempPath()) ('tg-scout-issue13-' + [guid]::NewGuid().ToString('N'))
$proofRepo = Join-Path $proofRoot 'repo'
git clone --no-local . $proofRepo
if ($LASTEXITCODE -ne 0) { throw 'Proof clone failed' }
$env:UV_PROJECT_ENVIRONMENT = Join-Path $proofRoot '.venv'
$env:PYTHONUTF8 = '1'
$env:TG_SCOUT_STATE_DIR = Join-Path $proofRoot 'manual'
$env:TG_SCOUT_CONFIG = Join-Path $proofRoot 'absent-config.json'
$env:TG_SCOUT_SESSION = Join-Path $proofRoot 'absent.session'
Push-Location $proofRepo
try {
    git switch --detach c271d8da8640d9bad35de3898cd9e4041696c3f4
    if ($LASTEXITCODE -ne 0) { throw 'Base checkout failed' }
    uv sync --locked --dev --python 3.12
    if ($LASTEXITCODE -ne 0) { throw 'Dependency sync failed' }
    uv run --locked python -B -m pytest tests -q -p no:cacheprovider --basetemp (Join-Path $proofRoot 'base-pytest') *> (Join-Path $proofRoot 'base.txt')
    $baseExit = $LASTEXITCODE
    Get-Content (Join-Path $proofRoot 'base.txt') -Tail 1
    if ($baseExit -ne 0) { throw 'Base tests failed' }
    git switch --detach 5c91b6645cb3a408a4f37d14e50f46d1c889f306
    if ($LASTEXITCODE -ne 0) { throw 'Regression checkout failed' }
    uv run --locked python -B -m pytest tests/test_stopword_normalization.py -q -p no:cacheprovider --tb=short --basetemp (Join-Path $proofRoot 'before-pytest') *> (Join-Path $proofRoot 'before.txt')
    $beforeExit = $LASTEXITCODE
    Get-Content (Join-Path $proofRoot 'before.txt') -Tail 1
    if ($beforeExit -ne 1) { throw 'Expected the regression-only tests to fail' }
    git switch --detach $head
    if ($LASTEXITCODE -ne 0) { throw 'Head checkout failed' }
    uv run --locked python -B -m pytest tests -q -p no:cacheprovider --basetemp (Join-Path $proofRoot 'after-pytest') --junitxml (Join-Path $proofRoot 'after-junit.xml') -o junit_logging=all *> (Join-Path $proofRoot 'after.txt')
    $afterExit = $LASTEXITCODE
    Get-Content (Join-Path $proofRoot 'after.txt') -Tail 1
    if ($afterExit -ne 0) { throw 'Head tests failed' }
    [pscustomobject]@{ head = $head; base_exit = $baseExit; before_exit = $beforeExit; after_exit = $afterExit; proof_root = $proofRoot } | ConvertTo-Json
} finally {
    Pop-Location
}
```

Recorded results: base exit 0 with 126 passed; regression-only exit 1 with 49 failed and 12 passed; fixed head exit 0 with 187 passed, including all 61 added cases. The full command follows `.github/workflows/offline-tests.yml`.

The after JUnit report contains 187 tests, zero failures, and zero errors. The new cases launch 165 separate CLI processes, with 127 successful commands and 38 expected validation failures. To print each exact argument, exit code, output, and file hash, run the committed [regressions](../../tests/test_stopword_normalization.py) with `-s` and a fresh `--basetemp`.

The decisive before failure is `E assert True is False` in `test_equivalent_stopwords_across_cli_processes`. Legacy duplicate detection also reports `Left contains 3 more items`. Those same assertions pass after the fix.

## Actual CLI before and after

After the replay, these commands run the installed entry point from its head checkout. Each command starts a fresh process. The bootstrap above supplies synthetic state and absent config and session paths.

```powershell
Push-Location $proofRepo
uv run --locked tg-scout rules --format json add-stopword 'ＡＩ　招聘'
uv run --locked tg-scout rules --format json add-stopword 'AI 招聘'
uv run --locked tg-scout rules --format json rm-stopword 'ai 招聘'
uv run --locked tg-scout rules --format json show
Pop-Location
```

All four exit 0. Before, the second add returns `changed:true` and stores both spellings; removal leaves `ＡＩ　招聘`. After, the second add returns `changed:false` and retains only `ＡＩ　招聘`; removal leaves `stopwords:[]`, confirmed by the next `show` process.

The actual second-add stdout before and after, followed by the fixed removal stdout, is:

```json
{"kind":"rules","action":"add-stopword","changed":true,"rules":{"stopwords":["ＡＩ　招聘","AI 招聘"],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
{"kind":"rules","action":"add-stopword","changed":false,"rules":{"stopwords":["ＡＩ　招聘"],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
{"kind":"rules","action":"rm-stopword","changed":true,"rules":{"stopwords":[],"regex":[],"blocked_chats":[],"blocked_senders":[],"multi_bot_threshold":2}}
```

In the recorded Windows run, the exact `rules.json` SHA-256 after both the first and equivalent adds is `109a1cd05c0ecf77b719d1b47758a2f6b38d8ac9c63b168f0a4eec99e8816db6`. The original fullwidth spelling remains readable. Compare hashes within a run because filesystem newline conventions can affect bytes across operating systems.

For an exact U+200B argument, `add-stopword` exits 1, emits no stdout, and creates no `rules.json`. Its stderr is:

```json
{"ok": false, "error": {"type": "ValueError", "message": "Stopword must not be empty"}}
```

`add-regex broken '('` exits 1 with a structured `ValueError` and no traceback. The recorded file SHA-256 before and after is `70d0a719a408dcf82ed674b1eec04b595ea379e17ab3301ad1dbf4cdb10dd1ce`. Valid regex matching and safe skipping of a legacy invalid regex pass in the same suite.

## Regression contract and persistence impact

- Sixteen equivalent spelling cases cover fullwidth and halfwidth forms, casefold, NFKC digits and compatibility characters, U+200B, U+2060, U+FEFF, U+00AD, CJK spacing, and separator obfuscation. Each verifies exact and equivalent duplicate adds, original spelling, fresh-process show, synthetic detection, equivalent removal, and missing removal.
- `AI 招聘` versus `AI招聘` and `free btc` versus `freebtc` remain separately stored and matched.
- Thirty-six cases reject empty, whitespace, Cf, and soft-hyphen inputs for both add and remove, with absent and existing files. They verify structured nonzero failures and unchanged bytes or absence.
- Four legacy ordering cases retain every old-schema field and entry on show and no-op add. Detection emits one flag using the first matching stored spelling. Removing a semantic rule deletes all its equivalents and retains unrelated stopwords, inactive invisible legacy entries, regex rules, blocked chats, blocked senders, and the threshold.
- Exact removal, missing removal without file creation or byte changes, valid regex, and invalid regex protection remain covered. Detection checks call the real `detect_noise_flags` on synthetic messages and CLI-persisted rules.

The change is a two-way code change with a local stopword blast radius. The JSON schema and matching grammar remain unchanged. Legacy lists are not migrated on read or equivalent add. An explicit remove now deletes all spellings of that semantic rule; reverting code cannot reconstruct entries a user explicitly removed.
