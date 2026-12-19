<p align="center">
  <img src="assets/logo.svg" width="128" alt="alfred-websearch logo">
</p>

# alfred-websearch

Manage Alfred 5 **custom Web Search** keywords from the CLI. Alfred has no
public API for these entries, so this tool edits Alfred's own synced
`prefs.plist` directly — with a backup, an atomic write, `plutil -lint`, a
read-back, and a change log.

Built 2026-12-19 for the `jw` → JustWatch US search shortcut and reusable for
any future keyword.

## Use

```bash
alfred-websearch list                         # all custom keywords
alfred-websearch get jw --json                # keyword (case-insens.) or ID prefix
alfred-websearch add kw 'https://example.com/search?q={query}' \
    --name 'Example' --reload                 # add (refused if keyword exists)
alfred-websearch add kw '...{query}' --replace --reload
alfred-websearch remove kw --yes --reload     # --yes is required
alfred-websearch reload                       # restart Alfred after an edit
alfred-websearch doctor [keyword] [--json]    # path, count, warnings, checks
```

`--reload` / `reload` uses `killall -TERM Alfred` then `open -a "Alfred 5"`.
It deliberately does **not** use AppleScript: in agent sessions
`osascript ... tell application "Alfred 5"` triggers a macOS Automation (TCC)
prompt and blocks until a human answers.

Exit codes: `0` OK, `1` error, `2` refused (needs `--yes` / `--replace`, or
ambiguous match).

## Current machine: `jw`

| Keyword | Name | URL |
|---|---|---|
| `jw` | JustWatch | `https://www.justwatch.com/us/search?q={query}` |

ID `5910FEF7-5BD0-40B2-A30C-400649BE5546`; enabled. Type `jw <title>` in
Alfred to search JustWatch (US). The pre-existing `nf` → JustWatch (TW)
shortcut was left untouched.

## Where the data lives

- Store: `<current Alfred.alfredpreferences>/preferences/features/websearch/prefs.plist`
  (current folder read from `~/Library/Application Support/Alfred/prefs.json`).
  Top-level dictionary `customSites`, UUID keys, each with `enabled`,
  `keyword`, `text` (label), `url`.
- Backups: `~/.alfred-websearch/backups/prefs-<timestamp>.plist`
- Change log: `~/.alfred-websearch/changes.jsonl`
- Shared machinery: only the one plist above. Keyword duplicates are legal in
  Alfred but confusing, so `add` refuses them and `doctor` warns about existing
  ones (currently `4k`, `mb`, `wk3`).

## Safety rules the CLI enforces

- URL must be `http(s)` and contain `{query}`; keyword must not contain spaces.
- Duplicate keyword is refused unless `--replace` matches exactly one entry
  (the UUID is kept on replace).
- Every write: backup → temp file in the same folder → `plutil -lint` → atomic
  replace → read back → append the JSONL log; a failed lint restores the backup.
- `remove` needs `--yes`; ambiguous queries need a full ID.
- `doctor` fails only on structural problems (unreadable store, empty/invalid
  URL, missing/disabled requested keyword) and only warns for the pre-existing
  oddities.

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `ALFRED_WEBSEARCH_PREFS` | resolved from `prefs.json` | override the plist path (tests) |
| `ALFRED_WEBSEARCH_STATE_DIR` | `~/.alfred-websearch` | backup/log location |
| `ALFRED_WEBSEARCH_RELOAD` | unset | `0` makes reload a no-op |
| `ALFRED_WEBSEARCH_APP` | `Alfred 5` | app name passed to `open -a` |

## Verify

```bash
python3 test_alfred_websearch.py
alfred-websearch get jw --json
alfred-websearch doctor jw --json
```

`test_alfred_websearch.py` is stdlib-only (10 tests): list/get, add, replace,
duplicate refusal, invalid input, remove, doctor, reload-disabled. Tests use a
temporary plist and never read or write the real Alfred store.

## Files

- `alfred_websearch.py` — the CLI (standard library only, Python 3.9+).
- `test_alfred_websearch.py` — regression tests.
- `CHANGELOG.md` — Keep a Changelog history.
- `assets/logo.svg` — project mark.

Install globally: `ln -sf "$PWD/alfred_websearch.py" ~/.local/bin/alfred-websearch`.

Discovery: local capability card `alfred-websearch`; project index entry
`a_coding-26-12-19-alfred-websearch-cd5ecbdc`.
