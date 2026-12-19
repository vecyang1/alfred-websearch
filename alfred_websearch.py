#!/usr/bin/env python3
"""alfred-websearch — manage Alfred 5 custom Web Search keywords from the CLI.

Alfred stores custom Web Searches in its own synced preferences:

    <current Alfred.alfredpreferences>/preferences/features/websearch/prefs.plist

This CLI edits that store directly (read it back, lint it, keep a backup, log
every change) because Alfred has no public API for custom Web Searches.

Examples
--------
    alfred-websearch list
    alfred-websearch get jw
    alfred-websearch add jw 'https://www.justwatch.com/us/search?q={query}' \
        --name 'JustWatch (US)' --reload
    alfred-websearch doctor
    alfred-websearch reload

Exit codes: 0 = OK, 1 = error, 2 = refused (needs --yes / --replace).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

APP_NAME = os.environ.get("ALFRED_WEBSEARCH_APP", "Alfred 5")
ALFRED_SUPPORT = Path.home() / "Library" / "Application Support" / "Alfred"
STATE_DIR = Path(os.environ.get("ALFRED_WEBSEARCH_STATE_DIR", str(Path.home() / ".alfred-websearch")))
PREFS_ENV = "ALFRED_WEBSEARCH_PREFS"
PLACEHOLDER = "{query}"


# --------------------------------------------------------------------------
# Store resolution / IO
# --------------------------------------------------------------------------

def prefs_path() -> Path:
    """Resolve Alfred's *current* synced preference folder at call time."""
    override = os.environ.get(PREFS_ENV)
    if override:
        return Path(override).expanduser()
    pointer = ALFRED_SUPPORT / "prefs.json"
    root = ALFRED_SUPPORT / "Alfred.alfredpreferences"
    try:
        if pointer.exists():
            current = json.loads(pointer.read_text(encoding="utf-8")).get("current")
            if current:
                root = Path(current).expanduser()
    except (OSError, ValueError):
        pass
    return root / "preferences" / "features" / "websearch" / "prefs.plist"


def load_store(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Alfred web-search prefs not found: {path}")
    with open(path, "rb") as fh:
        store = plistlib.load(fh)
    if not isinstance(store, dict):
        raise ValueError(f"unexpected plist root in {path}")
    sites = store.get("customSites", {})
    if not isinstance(sites, dict):
        raise ValueError(f"'customSites' is not a dictionary in {path}")
    store["customSites"] = sites
    return store


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _log_change(action: str, keyword: str, entry_id: str, **extra: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": action,
            "keyword": keyword,
            "id": entry_id,
            **extra,
        }
        with open(STATE_DIR / "changes.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass  # logging must never block the edit


def save_store(path: Path, store: dict, *, action: str, keyword: str, entry_id: str) -> dict:
    """Back up, atomically write binary plist, lint it, read it back."""
    path = Path(path)
    backups = STATE_DIR / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    backup = backups / f"prefs-{_stamp()}.plist"
    shutil.copy2(path, backup)

    mode = stat.S_IMODE(path.stat().st_mode)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as fh:
            plistlib.dump(store, fh, fmt=plistlib.FMT_BINARY, sort_keys=False)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    lint = subprocess.run(["plutil", "-lint", str(path)], capture_output=True, text=True)
    if lint.returncode != 0:
        shutil.copy2(backup, path)
        raise RuntimeError(f"plutil -lint failed; restored backup: {lint.stdout}{lint.stderr}")

    reread = load_store(path)  # read-after-write verification, same truth Alfred reads
    _log_change(action, keyword, entry_id, backup=str(backup))
    return reread


# --------------------------------------------------------------------------
# Entry helpers
# --------------------------------------------------------------------------

def _keyword(entry: dict) -> str:
    return str(entry.get("keyword") or "")


def _name(entry: dict) -> str:
    return str(entry.get("text") or entry.get("name") or "")


def _validate_keyword(keyword: str) -> str:
    kw = (keyword or "").strip()
    if not kw:
        raise ValueError("keyword must not be empty")
    if any(ch.isspace() for ch in kw):
        raise ValueError("keyword must not contain whitespace (Alfred splits the query at the first space)")
    if "{" in kw or "}" in kw:
        raise ValueError("keyword must not contain braces")
    return kw


def _validate_url(url: str) -> str:
    url = (url or "").strip()
    if PLACEHOLDER not in url:
        raise ValueError(f"URL must contain the {PLACEHOLDER} placeholder")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("URL must be an absolute http(s) URL")
    return url


def find_entries(sites: dict, query: str) -> list[tuple[str, dict]]:
    """Find by exact ID / unique ID prefix, then by keyword (case-insensitive)."""
    if not query:
        return []
    if query in sites:
        return [(query, sites[query])]
    q = query.lower()
    by_prefix = [(k, v) for k, v in sites.items() if k.lower().startswith(q)]
    if len(by_prefix) == 1:
        return by_prefix
    by_kw = [(k, v) for k, v in sites.items() if _keyword(v).lower() == q]
    return by_kw if by_kw else by_prefix


def entry_dict(entry_id: str, entry: dict) -> dict:
    url = str(entry.get("url") or "")
    return {
        "id": entry_id,
        "keyword": _keyword(entry),
        "name": _name(entry),
        "url": url,
        "enabled": bool(entry.get("enabled", True)),
        "has_query_placeholder": PLACEHOLDER in url,
    }


def _sorted_ids(sites: dict) -> list[str]:
    return sorted(sites, key=lambda k: (_keyword(sites[k]).lower(), _name(sites[k]).lower(), k))


def _print_entry(entry_id: str, entry: dict) -> None:
    d = entry_dict(entry_id, entry)
    print(f"keyword : {d['keyword']}")
    print(f"name    : {d['name']}")
    print(f"url     : {d['url']}")
    print(f"enabled : {'yes' if d['enabled'] else 'no'}")
    print(f"id      : {entry_id}")


# --------------------------------------------------------------------------
# Alfred process control
# --------------------------------------------------------------------------

def _alfred_running() -> bool:
    return subprocess.run(["pgrep", "-x", "Alfred"], capture_output=True).returncode == 0


def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


def reload_alfred() -> int:
    """Restart Alfred so it re-reads prefs.plist. This briefly closes Alfred.

    SIGTERM instead of AppleScript: `osascript ... tell application "Alfred 5" to
    quit` raises a macOS Automation permission prompt in agent sessions and
    blocks until a human answers.
    """
    if os.environ.get("ALFRED_WEBSEARCH_RELOAD") == "0":
        print("reload skipped (ALFRED_WEBSEARCH_RELOAD=0)")
        return 0
    was_running = _alfred_running()
    if was_running:
        stopped = subprocess.run(
            ["killall", "-TERM", "Alfred"], capture_output=True, text=True, timeout=15,
        )
        # killall exits 1 when the process has just vanished, which is fine here.
        if stopped.returncode not in (0, 1):
            print(stopped.stderr.strip() or "could not stop Alfred", file=sys.stderr)
            return 1
        if not _wait_for(lambda: not _alfred_running(), 6):
            print("Alfred is still running after SIGTERM; not force-killing it.", file=sys.stderr)
            return 1
    opened = subprocess.run(["open", "-a", APP_NAME], capture_output=True, text=True, timeout=15)
    if opened.returncode != 0:
        print(opened.stderr.strip() or "could not open Alfred", file=sys.stderr)
        return 1
    if not _wait_for(_alfred_running, 8):
        print("Alfred did not come back after relaunch.", file=sys.stderr)
        return 1
    time.sleep(0.6)  # let Alfred finish loading preferences
    print(f"Alfred restarted (pid {subprocess.run(['pgrep', '-x', 'Alfred'], capture_output=True, text=True).stdout.strip()})")
    return 0


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_list(args) -> int:
    path = prefs_path()
    store = load_store(path)
    sites = store["customSites"]
    rows = [entry_dict(i, sites[i]) for i in _sorted_ids(sites)]
    if args.json:
        print(json.dumps({"prefs": str(path), "count": len(rows), "sites": rows}, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print(f"No custom web searches. Store: {path}")
        return 0
    w = min(max(len(r["keyword"]) for r in rows), 14)
    print(f"{'KEYWORD':<{w}}  {'ON':<3}  {'NAME':<28}  ID  URL")
    for r in rows:
        print(f"{r['keyword']:<{w}}  {'yes' if r['enabled'] else 'no':<3}  {r['name'][:28]:<28}  {r['id']}  {r['url']}")
    print(f"\n{len(rows)} custom web search(es) · {path}")
    return 0


def cmd_get(args) -> int:
    store = load_store(prefs_path())
    matches = find_entries(store["customSites"], args.query)
    if not matches:
        print(f"No custom web search matches '{args.query}'.", file=sys.stderr)
        return 1
    if args.json:
        entries = [entry_dict(i, e) for i, e in matches]
        print(json.dumps(entries[0] if len(entries) == 1 else entries, ensure_ascii=False, indent=2))
        return 0
    for n, (entry_id, entry) in enumerate(matches):
        if n:
            print()
        _print_entry(entry_id, entry)
    if len(matches) > 1:
        print(f"\n{len(matches)} matches for '{args.query}'.", file=sys.stderr)
    return 0


def cmd_add(args) -> int:
    try:
        keyword = _validate_keyword(args.keyword)
        url = _validate_url(args.url)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    name = (args.name or keyword).strip()
    if not name:
        print("error: --name must not be empty", file=sys.stderr)
        return 1

    path = prefs_path()
    store = load_store(path)
    sites = store["customSites"]
    same_keyword = [(k, v) for k, v in sites.items() if _keyword(v).lower() == keyword.lower()]

    if same_keyword and not args.replace:
        print(f"error: keyword '{keyword}' already exists:", file=sys.stderr)
        for entry_id, entry in same_keyword:
            print(f"  {entry_id}  {_name(entry)}  {entry.get('url')}", file=sys.stderr)
        print("Use --replace to update the existing entry, or pick another keyword.", file=sys.stderr)
        return 2
    if same_keyword and len(same_keyword) > 1:
        print(f"error: {len(same_keyword)} entries already use '{keyword}'; refusing an ambiguous replace.", file=sys.stderr)
        return 2

    if same_keyword:
        entry_id, entry = same_keyword[0]
        entry["keyword"] = keyword
        entry["text"] = name
        entry["url"] = url
        action = "update"
        verb = "UPDATED"
    else:
        entry_id = str(uuid.uuid4()).upper()
        disabled = getattr(args, "disabled", False)
        entry = {"enabled": not disabled, "keyword": keyword, "text": name, "url": url}
        sites[entry_id] = entry
        action = "add"
        verb = "ADDED"

    save_store(path, store, action=action, keyword=keyword, entry_id=entry_id)
    print(f"{verb} custom web search '{keyword}' → {name}")
    print(f"  url: {url}")
    print(f"  id : {entry_id}")
    if args.reload:
        return reload_alfred()
    print("Run 'alfred-websearch reload' so Alfred picks up the change.")
    return 0


def cmd_remove(args) -> int:
    path = prefs_path()
    store = load_store(path)
    sites = store["customSites"]
    matches = find_entries(sites, args.query)
    if len(matches) != 1:
        if not matches:
            print(f"No custom web search matches '{args.query}'.", file=sys.stderr)
        else:
            print(f"'{args.query}' matches {len(matches)} entries; use the full ID.", file=sys.stderr)
            for entry_id, entry in matches:
                print(f"  {entry_id}  {_keyword(entry)}  {_name(entry)}", file=sys.stderr)
        return 1
    entry_id, entry = matches[0]
    if not args.yes:
        print(f"Refusing to delete {entry_id} ({_keyword(entry)} → {_name(entry)}) without --yes.")
        return 2
    keyword = _keyword(entry)
    sites.pop(entry_id, None)
    save_store(path, store, action="remove", keyword=keyword, entry_id=entry_id)
    print(f"REMOVED custom web search '{keyword}' ({entry_id})")
    if args.reload:
        return reload_alfred()
    print("Run 'alfred-websearch reload' so Alfred picks up the change.")
    return 0


def cmd_reload(args) -> int:
    return reload_alfred()


def cmd_doctor(args) -> int:
    path = prefs_path()
    problems: list[str] = []
    warnings: list[str] = []
    try:
        store = load_store(path)
    except Exception as exc:  # noqa: BLE001 - surfaced verbatim
        print(f"FAIL cannot read prefs: {exc}", file=sys.stderr)
        return 1
    sites = store["customSites"]
    ids = _sorted_ids(sites)

    # Duplicate keywords are legal in Alfred (the last one wins) but confusing.
    seen: dict[str, list[str]] = {}
    for i in ids:
        seen.setdefault(_keyword(sites[i]).lower(), []).append(i)
    for kw, dup_ids in sorted(seen.items()):
        if len(dup_ids) > 1:
            warnings.append(f"duplicate keyword '{kw}' × {len(dup_ids)}: {', '.join(dup_ids)}")

    for i in ids:
        e = sites[i]
        kw, url = _keyword(e), str(e.get("url") or "")
        if not kw:
            problems.append(f"entry {i} has no keyword")
        if PLACEHOLDER not in url:
            warnings.append(f"{kw or i}: URL has no {PLACEHOLDER} placeholder: {url}")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            problems.append(f"{kw or i}: invalid URL: {url}")

    if args.keyword:
        matches = [i for i in ids if _keyword(sites[i]).lower() == args.keyword.lower()]
        if not matches:
            problems.append(f"keyword '{args.keyword}' is not present")
        for i in matches:
            e = sites[i]
            if not e.get("enabled", True):
                problems.append(f"keyword '{args.keyword}' exists but is disabled ({i})")
            if PLACEHOLDER not in str(e.get("url") or ""):
                problems.append(f"keyword '{args.keyword}' URL has no {PLACEHOLDER}: {e.get('url')}")
            if len(matches) > 1:
                problems.append(f"keyword '{args.keyword}' is ambiguous: {len(matches)} entries")

    running = _alfred_running()
    report = {
        "ok": not problems,
        "prefs": str(path),
        "entry_count": len(ids),
        "alfred_running": running,
        "problems": problems,
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"prefs:  {path}  ({len(ids)} custom searches)")
        print(f"alfred: {'running' if running else 'not running'}")
        if args.keyword:
            matches = [i for i in ids if _keyword(sites[i]).lower() == args.keyword.lower()]
            print(f"keyword '{args.keyword}': {'present' if matches else 'MISSING'}")
            for i in matches:
                print(f"  {i}  {_name(sites[i])}  ...{_keyword(sites[i])}...  {sites[i].get('url')}")
        for w in warnings:
            print(f"warn: {w}")
        for p in problems:
            print(f"FAIL: {p}")
        print("PASS" if not problems else "FAIL")
    return 0 if not problems else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="alfred-websearch",
        description="Manage Alfred 5 custom Web Search keywords (reads/writes Alfred's own prefs.plist).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("list", help="list all custom web searches")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("get", help="show entries matching a keyword or ID prefix")
    s.add_argument("query", help="keyword (case-insensitive) or ID / ID prefix")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_get)

    s = sub.add_parser("add", help="add a keyword, or --replace an existing keyword")
    s.add_argument("keyword", help="Alfred keyword, e.g. jw (no spaces)")
    s.add_argument("url", help=f"search URL containing {PLACEHOLDER}")
    s.add_argument("--name", help="label shown in Alfred results (default: keyword)")
    s.add_argument("--replace", action="store_true", help="update the single existing entry with this keyword")
    s.add_argument("--disabled", action="store_true", help="create the entry disabled")
    s.add_argument("--reload", action="store_true", help="restart Alfred after writing")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("remove", help="delete one entry (requires --yes)")
    s.add_argument("query", help="keyword or ID prefix")
    s.add_argument("--yes", action="store_true", help="confirm deletion")
    s.add_argument("--reload", action="store_true")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("reload", help="restart Alfred so it re-reads prefs.plist")
    s.set_defaults(func=cmd_reload)

    s = sub.add_parser("doctor", help="show prefs path, structure warnings, optionally verify a keyword")
    s.add_argument("keyword", nargs="?", help="keyword to verify (exists, enabled, has {query})")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_doctor)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
