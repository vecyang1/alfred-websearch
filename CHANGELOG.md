# Changelog

All notable changes to this project are documented here.

## [0.1.2] — 2026-12-19

### Added

- MIT `LICENSE` and a license badge.
- Public README getting-started steps, release badge, and the
  `Agent 接入与分布式共建` contribution section.
- `.env.example` documenting optional shell environment overrides.

### Changed

- README example section no longer describes the author's machine.

## [0.1.1] — 2026-12-19

### Added

- Project logo and README header.
- `.gitignore` for Python caches and macOS metadata.

## [0.1.0] — 2026-12-19

### Added

- `alfred-websearch` CLI: `list`, `get`, `add`, `remove`, `reload`, `doctor`.
- Safe write path for Alfred's `customSites` plist: backup, atomic replace,
  `plutil -lint`, read-back, JSONL change log; duplicate-keyword refusal and
  `--replace`; `--yes` guard for deletion; optional `--reload`.
- Live `jw` → JustWatch (US) search: `https://www.justwatch.com/us/search?q={query}`,
  ID `5910FEF7-5BD0-40B2-A30C-400649BE5546`.
- Stdlib-only test suite (10 tests).
- README, installed `~/.local/bin/alfred-websearch` symlink, local capability
  registry discoverability.

### Changed

- `reload` uses `killall -TERM Alfred` + `open -a` instead of AppleScript,
  which raised a macOS Automation prompt and blocked in agent sessions.
