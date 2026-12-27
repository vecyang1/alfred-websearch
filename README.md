<p align="center">
  <img src="assets/logo.svg" width="128" alt="alfred-websearch logo">
</p>

<p align="center">
  <a href="https://github.com/vecyang1/alfred-websearch"><img src="https://img.shields.io/badge/GitHub-Repository-181717?style=for-the-badge&logo=github" alt="GitHub Repository"></a>
  <a href="https://github.com/vecyang1/alfred-websearch/releases/latest"><img src="https://img.shields.io/github/v/release/vecyang1/alfred-websearch?style=for-the-badge" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow?style=for-the-badge" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.9+">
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
alfred-websearch shortcuts [--json]           # hotkeys, Spotlight conflicts, collisions
alfred-websearch export-backup ./snapshot [--dry-run] [--no-macos-plists] [--json]
```

`--reload` / `reload` uses `killall -TERM Alfred` then `open -a "Alfred 5"`.
It deliberately does **not** use AppleScript: in agent sessions
`osascript ... tell application "Alfred 5"` triggers a macOS Automation (TCC)
prompt and blocks until a human answers.

Exit codes: `0` OK, `1` error, `2` refused (needs `--yes` / `--replace`, or
ambiguous match).

## Example: `jw` → JustWatch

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
| `ALFRED_WEBSEARCH_ROOT` | resolved from `prefs.json` | override `Alfred.alfredpreferences` root (tests) |
| `ALFRED_MACOS_PREFS_DIR` | `~/Library/Preferences` | override macOS preferences folder (tests) |
| `ALFRED_SYMBOLIC_HOTKEYS_PLIST` | `com.apple.symbolichotkeys.plist` | override Spotlight hotkey plist (tests) |
| `ALFRED_WEBSEARCH_STATE_DIR` | `~/.alfred-websearch` | backup/log location |
| `ALFRED_WEBSEARCH_RELOAD` | unset | `0` makes reload a no-op |
| `ALFRED_WEBSEARCH_APP` | `Alfred 5` | app name passed to `open -a` |

See [.env.example](.env.example) for the optional values; the CLI reads the
shell environment directly and does not load `.env` files.

## Getting started

```bash
git clone https://github.com/vecyang1/alfred-websearch.git
cd alfred-websearch
mkdir -p ~/.local/bin && ln -sf "$PWD/alfred_websearch.py" ~/.local/bin/alfred-websearch
```

Requires Python 3.9+ and macOS with Alfred 5 installed. Run `alfred-websearch --help`.

## Verify

```bash
python3 test_alfred_websearch.py
alfred-websearch get jw --json
alfred-websearch doctor jw --json
```

`test_alfred_websearch.py` is stdlib-only (13 tests): list/get, add, replace,
duplicate refusal, invalid input, remove, doctor, reload-disabled, shortcuts
decoding & Spotlight conflict detection, secret-redacted idempotent backup
export, and fail-closed leak abort. Tests use temporary directories and never
read or write the real Alfred store.

## Files

- `alfred_websearch.py` — the CLI (standard library only, Python 3.9+).
- `test_alfred_websearch.py` — regression tests.
- `CHANGELOG.md` — Keep a Changelog history.
- `assets/logo.svg` — project mark.
- `.env.example` — optional environment-variable reference.

Discovery: local capability card `alfred-websearch`; project index entry
`a_coding-26-12-19-alfred-websearch-cd5ecbdc`.

## Agent 接入与分布式共建

> Agent接入后可自行推理, 也可以完善和提交回改进。

`alfred-websearch --help` is the starting point; `list --json`, `get <keyword> --json`,
`doctor [keyword] --json`, `shortcuts --json`, and `export-backup <dest> --dry-run --json`
give machine-readable state, conflict diagnostics, and sanitized backup exports from the
same code path as the CLI. 外部 agent 可先读这些输出来判断 Alfred 的 store 路径、重复
关键字、快捷键冲突和缺失占位符，不必让用户手工转述界面。

发现边界情况、兼容问题或想扩展文档时，请修改 `alfred_websearch.py`，运行
`python3 test_alfred_websearch.py`，然后向上游提交 PR。不要把真实的 Alfred
`prefs.plist` 或备份上传到 issue。

## License

[MIT](LICENSE) © 2026 Vec
