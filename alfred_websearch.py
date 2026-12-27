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
    alfred-websearch shortcuts [--json]
    alfred-websearch export-backup ./snapshot [--dry-run] [--json]
    alfred-websearch reload

Exit codes: 0 = OK, 1 = error, 2 = refused (needs --yes / --replace).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

APP_NAME = os.environ.get("ALFRED_WEBSEARCH_APP", "Alfred 5")
ALFRED_SUPPORT = Path.home() / "Library" / "Application Support" / "Alfred"
STATE_DIR = Path(os.environ.get("ALFRED_WEBSEARCH_STATE_DIR", str(Path.home() / ".alfred-websearch")))
PREFS_ENV = "ALFRED_WEBSEARCH_PREFS"
ROOT_ENV = "ALFRED_WEBSEARCH_ROOT"
MACOS_PREFS_ENV = "ALFRED_MACOS_PREFS_DIR"
SYMBOLIC_HOTKEYS_ENV = "ALFRED_SYMBOLIC_HOTKEYS_PLIST"
PLACEHOLDER = "{query}"
REDACTED_SENTINEL = "__REDACTED_SECRET__"

SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|auth|bearer|app_id|private_key)",
    re.IGNORECASE,
)
SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_proj_key", re.compile(r"sk-proj-[A-Za-z0-9_-]{16,}")),
    ("openai_or_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_classic_token", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("1password_token", re.compile(r"\bop_[A-Za-z0-9]{20,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
SECRET_VALUE_RE = re.compile("|".join(f"(?:{p.pattern})" for _, p in SECRET_VALUE_PATTERNS))

EXCLUDED_NAMES = frozenset({".DS_Store", "__pycache__", ".git"})
EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".log")
BACKUP_TEXT_EXTS = frozenset({
    ".plist", ".json", ".txt", ".env", ".cfg", ".conf", ".ini", ".py", ".sh",
    ".zsh", ".bash", ".js", ".mjs", ".ts", ".rb", ".php", ".applescript",
    ".scpt", ".yaml", ".yml", ".toml", ".xml", ".data", ".md",
})
VOLATILE_MACOS_PREF_KEYS = frozenset({
    "NSOSPLastRootDirectory",
    "NSNavPanelExpandedSizeForOpenMode",
    "lastFeature",
    "lastFeatureTS",
    "lastTab",
    "lastTabBuild",
    "automationtasks.lastNotified",
})
VOLATILE_MACOS_PREF_PREFIXES = (
    "NSWindow Frame ",
    "NSSplitView Subview Frames ",
    "NSToolbar Configuration ",
)
MACOS_KEYCODES: dict[int, str] = {
    0: "A", 1: "S", 2: "D", 3: "F", 4: "H", 5: "G", 6: "Z", 7: "X", 8: "C", 9: "V",
    11: "B", 12: "Q", 13: "W", 14: "E", 15: "R", 16: "Y", 17: "T", 18: "1", 19: "2",
    20: "3", 21: "4", 22: "6", 23: "5", 24: "=", 25: "9", 26: "7", 27: "-", 28: "8",
    29: "0", 30: "]", 31: "O", 32: "U", 33: "[", 34: "I", 35: "P", 36: "Return",
    37: "L", 38: "J", 39: "'", 40: "K", 41: ";", 42: "\\", 43: ",", 44: "/", 45: "N",
    46: "M", 47: ".", 48: "Tab", 49: "Space", 50: "`", 51: "Delete", 53: "Escape",
    96: "F5", 97: "F6", 98: "F7", 99: "F3", 100: "F8", 101: "F9", 103: "F11",
    109: "F10", 111: "F12", 117: "ForwardDelete", 118: "F4", 120: "F2", 122: "F1",
    123: "←", 124: "→", 125: "↓", 126: "↑",
}
MOD_CONTROL = 1 << 18   # 262144
MOD_OPTION = 1 << 19    # 524288
MOD_SHIFT = 1 << 17     # 131072
MOD_COMMAND = 1 << 20   # 1048576


# --------------------------------------------------------------------------
# Store resolution / IO
# --------------------------------------------------------------------------

def alfred_preferences_root() -> Path:
    """Resolve Alfred's *current* Alfred.alfredpreferences directory."""
    override_root = os.environ.get(ROOT_ENV)
    if override_root:
        return Path(override_root).expanduser()
    override_prefs = os.environ.get(PREFS_ENV)
    if override_prefs:
        p = Path(override_prefs).expanduser()
        parts = p.parts
        if len(parts) >= 4 and parts[-4:] == ("preferences", "features", "websearch", "prefs.plist"):
            return p.parents[3]
        return p.parent
    pointer = ALFRED_SUPPORT / "prefs.json"
    root = ALFRED_SUPPORT / "Alfred.alfredpreferences"
    try:
        if pointer.exists():
            current = json.loads(pointer.read_text(encoding="utf-8")).get("current")
            if current:
                root = Path(current).expanduser()
    except (OSError, ValueError):
        pass
    return root


def _alfred_localhash(root: Path) -> str | None:
    """Resolve the active localhash folder under preferences/local/."""
    pointer = ALFRED_SUPPORT / "prefs.json"
    if not os.environ.get(ROOT_ENV) and not os.environ.get(PREFS_ENV) and pointer.exists():
        try:
            lh = json.loads(pointer.read_text(encoding="utf-8")).get("localhash")
            if lh and (root / "preferences" / "local" / str(lh)).is_dir():
                return str(lh)
        except (OSError, ValueError):
            pass
    local_dir = root / "preferences" / "local"
    if local_dir.is_dir():
        subdirs = sorted(d.name for d in local_dir.iterdir() if d.is_dir())
        if subdirs:
            return subdirs[0]
    return None


def macos_preferences_dir() -> Path:
    override = os.environ.get(MACOS_PREFS_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Preferences"


def prefs_path() -> Path:
    """Resolve Alfred's *current* custom web search prefs.plist at call time."""
    override = os.environ.get(PREFS_ENV)
    if override:
        return Path(override).expanduser()
    return alfred_preferences_root() / "preferences" / "features" / "websearch" / "prefs.plist"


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


def _analyze_websearch_sites(sites: dict) -> tuple[list[str], list[str]]:
    """Return (problems, warnings) for a customSites dictionary."""
    problems: list[str] = []
    warnings: list[str] = []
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

    return problems, warnings


# --------------------------------------------------------------------------
# Shortcuts inventory, secret redaction & deterministic backup export
# --------------------------------------------------------------------------

def decode_macos_hotkey(
    key_code: int | None,
    mod_mask: int | None,
    string_val: str | None = None,
) -> str:
    """Decode macOS Carbon keycode + modifier mask to a readable shortcut."""
    if key_code is None and not mod_mask and not string_val:
        return ""
    mods = int(mod_mask or 0)
    parts: list[str] = []
    if mods & MOD_CONTROL:
        parts.append("⌃")
    if mods & MOD_OPTION:
        parts.append("⌥")
    if mods & MOD_SHIFT:
        parts.append("⇧")
    if mods & MOD_COMMAND:
        parts.append("⌘")
    key_label = ""
    if key_code is not None and int(key_code) in MACOS_KEYCODES:
        key_label = MACOS_KEYCODES[int(key_code)]
    elif string_val == " ":
        key_label = "Space"
    elif isinstance(string_val, str) and string_val.strip():
        key_label = string_val.strip().upper()
    elif key_code is not None:
        key_label = f"key{int(key_code)}"
    if not key_label and not parts:
        return ""
    return "".join(parts) + key_label


def _is_excluded_name(name: str) -> bool:
    if name in EXCLUDED_NAMES:
        return True
    if ".bak-" in name or ".tmp-" in name:
        return True
    if name.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def _load_plist_file(path: Path) -> object:
    with open(path, "rb") as fh:
        return plistlib.load(fh)


def _dump_xml_plist(data: object, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as fh:
        plistlib.dump(data, fh, fmt=plistlib.FMT_XML, sort_keys=True)


def sanitize_plist_dict(
    data: object,
    *,
    source_label: str,
    redacted_out: list[dict[str, str]],
    _prefix: str = "",
) -> object:
    """Recursively redact values whose key or content looks like a secret."""
    if isinstance(data, dict):
        out: dict = {}
        for k, v in data.items():
            key_str = str(k)
            full_key = f"{_prefix}{key_str}" if not _prefix else f"{_prefix}.{key_str}"
            if isinstance(v, str) and v and (SECRET_KEY_RE.search(key_str) or SECRET_VALUE_RE.search(v)):
                out[k] = REDACTED_SENTINEL
                redacted_out.append({"source": source_label, "key": full_key})
            else:
                out[k] = sanitize_plist_dict(
                    v,
                    source_label=source_label,
                    redacted_out=redacted_out,
                    _prefix=full_key,
                )
        return out
    if isinstance(data, list):
        items: list = []
        for idx, item in enumerate(data):
            full_key = f"{_prefix}[{idx}]"
            if isinstance(item, str) and item and SECRET_VALUE_RE.search(item):
                items.append(REDACTED_SENTINEL)
                redacted_out.append({"source": source_label, "key": full_key})
            else:
                items.append(
                    sanitize_plist_dict(
                        item,
                        source_label=source_label,
                        redacted_out=redacted_out,
                        _prefix=full_key,
                    )
                )
        return items
    return data


def _sanitize_workflow_info(
    info: dict,
    *,
    source_label: str,
    redacted_out: list[dict[str, str]],
) -> dict:
    """Sanitize workflow info.plist variables and secret user-config defaults."""
    sanitized = dict(info)
    if isinstance(sanitized.get("variables"), dict):
        sanitized["variables"] = sanitize_plist_dict(
            sanitized["variables"],
            source_label=source_label,
            redacted_out=redacted_out,
            _prefix="variables",
        )
    ucc = sanitized.get("userconfigurationconfig")
    if isinstance(ucc, list):
        new_ucc = []
        for idx, entry in enumerate(ucc):
            if not isinstance(entry, dict):
                new_ucc.append(entry)
                continue
            item = dict(entry)
            var_name = str(item.get("variable") or "")
            cfg = item.get("config")
            if isinstance(cfg, dict):
                cfg_copy = dict(cfg)
                default_val = cfg_copy.get("default")
                if isinstance(default_val, str) and default_val and (
                    SECRET_KEY_RE.search(var_name) or SECRET_VALUE_RE.search(default_val)
                ):
                    cfg_copy["default"] = REDACTED_SENTINEL
                    redacted_out.append({
                        "source": source_label,
                        "key": f"userconfigurationconfig[{idx}].{var_name or 'default'}",
                    })
                item["config"] = cfg_copy
            new_ucc.append(item)
        sanitized["userconfigurationconfig"] = new_ucc
    return sanitized


def _sanitize_macos_prefs_plist(data: dict) -> dict:
    """Strip volatile UI window/session keys from Alfred-Preferences plist."""
    cleaned: dict = {}
    for k, v in data.items():
        ks = str(k)
        if ks in VOLATILE_MACOS_PREF_KEYS:
            continue
        if any(ks.startswith(pref) for pref in VOLATILE_MACOS_PREF_PREFIXES):
            continue
        cleaned[k] = v
    return cleaned


def scan_tree_for_secrets(dest: Path) -> list[dict[str, str]]:
    """Fail-closed scan for unredacted secret patterns inside an export tree."""
    hits: list[dict[str, str]] = []
    max_scan_bytes = 5 * 1024 * 1024
    for file_path in sorted(dest.rglob("*")):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in BACKUP_TEXT_EXTS:
            continue
        try:
            if file_path.stat().st_size > max_scan_bytes:
                continue
            raw = file_path.read_bytes()
        except OSError:
            continue
        text = raw.decode("utf-8", errors="ignore")
        rel = str(file_path.relative_to(dest))
        for pat_name, pat in SECRET_VALUE_PATTERNS:
            if pat.search(text):
                hits.append({"file": rel, "pattern": pat_name})
    return hits


def read_spotlight_hotkeys(symbolic_plist: Path | None = None) -> dict:
    """Read macOS Spotlight hotkeys (#64 Spotlight Search, #65 Finder Search)."""
    if symbolic_plist is None:
        env_p = os.environ.get(SYMBOLIC_HOTKEYS_ENV)
        symbolic_plist = Path(env_p).expanduser() if env_p else (macos_preferences_dir() / "com.apple.symbolichotkeys.plist")
    result: dict = {"available": False, "64": None, "65": None}
    if not symbolic_plist.is_file():
        return result
    try:
        raw = _load_plist_file(symbolic_plist)
    except Exception:  # noqa: BLE001
        return result
    if not isinstance(raw, dict):
        return result
    hotkeys = raw.get("AppleSymbolicHotKeys")
    if not isinstance(hotkeys, dict):
        return result
    result["available"] = True
    for key_id in ("64", "65"):
        entry = hotkeys.get(key_id)
        if not isinstance(entry, dict):
            continue
        enabled = bool(entry.get("enabled", False))
        params = ((entry.get("value") or {}).get("parameters") or []) if isinstance(entry.get("value"), dict) else []
        key_code = int(params[1]) if len(params) >= 2 and isinstance(params[1], (int, float)) else None
        mod_mask = int(params[2]) if len(params) >= 3 and isinstance(params[2], (int, float)) else None
        result[key_id] = {
            "enabled": enabled,
            "parameters": [int(x) for x in params if isinstance(x, (int, float))],
            "shortcut": decode_macos_hotkey(key_code, mod_mask),
        }
    return result


def _resolve_workflow_vars(template: str, safe_vars: dict[str, str]) -> str:
    """Replace {var:name} placeholders using non-secret workflow variables."""
    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        return safe_vars.get(name, match.group(0))
    return re.sub(r"\{var:([^}]+)\}", _sub, template)


def collect_shortcuts_inventory(root: Path, symbolic_plist: Path | None = None) -> dict:
    """Collect a secret-free inventory of Alfred hotkeys, keywords, snippets, and collisions."""
    localhash = _alfred_localhash(root)
    global_hotkey = ""
    global_hotkey_raw: dict = {}
    if localhash:
        hk_path = root / "preferences" / "local" / localhash / "hotkey" / "prefs.plist"
        if hk_path.is_file():
            try:
                hk_doc = _load_plist_file(hk_path)
                if isinstance(hk_doc, dict) and isinstance(hk_doc.get("default"), dict):
                    global_hotkey_raw = {
                        k: hk_doc["default"][k]
                        for k in ("key", "mod", "string")
                        if k in hk_doc["default"]
                    }
                    global_hotkey = decode_macos_hotkey(
                        global_hotkey_raw.get("key"),
                        global_hotkey_raw.get("mod"),
                        global_hotkey_raw.get("string"),
                    )
            except Exception:  # noqa: BLE001
                pass

    spotlight = read_spotlight_hotkeys(symbolic_plist)
    spotlight_conflict = False
    spotlight_conflicts: list[str] = []
    if global_hotkey:
        for key_id, label in (("64", "Spotlight Search"), ("65", "Finder Search Window")):
            item = spotlight.get(key_id)
            if isinstance(item, dict) and item.get("enabled") and item.get("shortcut") == global_hotkey:
                spotlight_conflict = True
                spotlight_conflicts.append(f"{label} (#{key_id}: {item['shortcut']})")

    custom_ws_path = root / "preferences" / "features" / "websearch" / "prefs.plist"
    custom_websearches: list[dict] = []
    websearch_problems: list[str] = []
    websearch_warnings: list[str] = []
    if custom_ws_path.is_file():
        ws_store = load_store(custom_ws_path)
        sites = ws_store["customSites"]
        websearch_problems, websearch_warnings = _analyze_websearch_sites(sites)
        custom_websearches = [entry_dict(i, sites[i]) for i in _sorted_ids(sites)]

    builtin_overrides: list[dict] = []
    ws_dir = root / "preferences" / "features" / "websearch"
    if ws_dir.is_dir():
        for sub in sorted(ws_dir.iterdir()):
            sub_plist = sub / "prefs.plist"
            if not sub.is_dir() or not sub_plist.is_file():
                continue
            try:
                doc = _load_plist_file(sub_plist)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(doc, dict):
                continue
            disabled = bool(doc.get("disabled", False))
            kw = str(doc.get("keyword") or "")
            builtin_overrides.append({
                "id": sub.name,
                "disabled": disabled,
                "keyword": kw,
            })

    snippets: list[dict] = []
    snippet_dir = root / "snippets"
    if snippet_dir.is_dir():
        for coll in sorted(p for p in snippet_dir.iterdir() if p.is_dir() and not _is_excluded_name(p.name)):
            prefix = ""
            suffix = ""
            info_p = coll / "info.plist"
            if info_p.is_file():
                try:
                    cinfo = _load_plist_file(info_p)
                    if isinstance(cinfo, dict):
                        prefix = str(cinfo.get("snippetkeywordprefix") or "")
                        suffix = str(cinfo.get("snippetkeywordsuffix") or "")
                except Exception:  # noqa: BLE001
                    pass
            for jf in sorted(coll.glob("*.json")):
                try:
                    jd = json.loads(jf.read_text(encoding="utf-8"))
                    snip = jd.get("alfredsnippet") if isinstance(jd, dict) else None
                    if not isinstance(snip, dict):
                        continue
                    raw_kw = str(snip.get("keyword") or "")
                    snippets.append({
                        "collection": coll.name,
                        "name": str(snip.get("name") or jf.stem),
                        "keyword": f"{prefix}{raw_kw}{suffix}" if raw_kw else "",
                        "uid": str(snip.get("uid") or ""),
                    })
                except (OSError, ValueError):
                    continue

    workflows: list[dict] = []
    bound_hotkeys: list[dict] = []
    unbound_hotkey_triggers = 0
    wf_root = root / "workflows"
    if wf_root.is_dir():
        for wdir in sorted(p for p in wf_root.iterdir() if p.is_dir() and not _is_excluded_name(p.name)):
            info_p = wdir / "info.plist"
            if not info_p.is_file():
                continue
            try:
                info = _load_plist_file(info_p)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(info, dict):
                continue
            wname = str(info.get("name") or wdir.name)
            bundleid = str(info.get("bundleid") or "")
            disabled = bool(info.get("disabled", False))

            # Resolve non-secret workflow variables for keyword expansion only.
            safe_vars: dict[str, str] = {}
            ucc = info.get("userconfigurationconfig")
            if isinstance(ucc, list):
                for entry in ucc:
                    if not isinstance(entry, dict):
                        continue
                    vn = str(entry.get("variable") or "")
                    cfg = entry.get("config")
                    if vn and isinstance(cfg, dict):
                        dv = cfg.get("default")
                        if isinstance(dv, str) and not SECRET_KEY_RE.search(vn) and not SECRET_VALUE_RE.search(dv):
                            safe_vars[vn] = dv
            user_prefs_p = wdir / "prefs.plist"
            if user_prefs_p.is_file():
                try:
                    up = _load_plist_file(user_prefs_p)
                    if isinstance(up, dict):
                        for k, v in up.items():
                            ks = str(k)
                            if isinstance(v, str) and not SECRET_KEY_RE.search(ks) and not SECRET_VALUE_RE.search(v):
                                safe_vars[ks] = v
                except Exception:  # noqa: BLE001
                    pass

            wf_keywords: list[str] = []
            wf_hotkeys: list[dict] = []
            for obj in info.get("objects") or []:
                if not isinstance(obj, dict):
                    continue
                otype = str(obj.get("type") or "")
                cfg = obj.get("config") if isinstance(obj.get("config"), dict) else {}
                if otype == "alfred.workflow.trigger.hotkey":
                    hk_code = cfg.get("hotkey")
                    hk_mod = cfg.get("hotmod")
                    hk_str = cfg.get("hotstring")
                    if hk_code or hk_mod or hk_str:
                        decoded = decode_macos_hotkey(
                            int(hk_code) if isinstance(hk_code, (int, float)) else None,
                            int(hk_mod) if isinstance(hk_mod, (int, float)) else None,
                            str(hk_str) if hk_str else None,
                        )
                        item = {
                            "workflow": wname,
                            "bundleid": bundleid,
                            "shortcut": decoded,
                            "hotkey": hk_code,
                            "hotmod": hk_mod,
                            "action": cfg.get("action"),
                        }
                        wf_hotkeys.append(item)
                        bound_hotkeys.append(item)
                    else:
                        unbound_hotkey_triggers += 1
                elif otype.startswith("alfred.workflow.input."):
                    raw_kw = cfg.get("keyword")
                    if isinstance(raw_kw, str) and raw_kw.strip():
                        for part in raw_kw.split("||"):
                            resolved = _resolve_workflow_vars(part.strip(), safe_vars)
                            if resolved and resolved not in wf_keywords:
                                wf_keywords.append(resolved)

            workflows.append({
                "id": wdir.name,
                "name": wname,
                "bundleid": bundleid,
                "disabled": disabled,
                "keywords": wf_keywords,
                "hotkeys": wf_hotkeys,
            })

    # Detect cross-surface keyword collisions across enabled entries.
    kw_owners: dict[str, list[dict[str, str]]] = {}
    for ws in custom_websearches:
        if ws["enabled"] and ws["keyword"]:
            kw_owners.setdefault(ws["keyword"].lower(), []).append({
                "kind": "custom_websearch",
                "name": ws["name"],
                "id": ws["id"],
            })
    for bi in builtin_overrides:
        if not bi["disabled"] and bi["keyword"]:
            kw_owners.setdefault(bi["keyword"].lower(), []).append({
                "kind": "builtin_websearch",
                "name": bi["id"],
                "id": bi["id"],
            })
    for wf in workflows:
        if wf["disabled"]:
            continue
        for kw in wf["keywords"]:
            if "{var:" in kw:
                continue
            kw_owners.setdefault(kw.lower(), []).append({
                "kind": "workflow",
                "name": wf["name"],
                "id": wf["id"],
            })

    collisions = [
        {"keyword": kw, "count": len(owners), "owners": owners}
        for kw, owners in sorted(kw_owners.items())
        if len(owners) > 1
    ]

    remote_pages = 0
    pages_data = root / "remote" / "pages" / "pages.data"
    if pages_data.is_file():
        try:
            pd = _load_plist_file(pages_data)
            if isinstance(pd, dict) and isinstance(pd.get("pages"), list):
                remote_pages = len(pd["pages"])
        except Exception:  # noqa: BLE001
            pass

    return {
        "schema_version": 1,
        "global_hotkey": global_hotkey,
        "global_hotkey_raw": global_hotkey_raw,
        "spotlight": spotlight,
        "spotlight_conflict": spotlight_conflict,
        "spotlight_conflicts": spotlight_conflicts,
        "counts": {
            "custom_websearches": len(custom_websearches),
            "builtin_overrides": len(builtin_overrides),
            "snippets": len(snippets),
            "workflows": len(workflows),
            "workflow_bound_hotkeys": len(bound_hotkeys),
            "workflow_unbound_hotkey_triggers": unbound_hotkey_triggers,
            "remote_pages": remote_pages,
            "collisions": len(collisions),
            "websearch_problems": len(websearch_problems),
            "websearch_warnings": len(websearch_warnings),
        },
        "custom_websearches": custom_websearches,
        "builtin_overrides": builtin_overrides,
        "snippets": snippets,
        "workflows": workflows,
        "bound_hotkeys": bound_hotkeys,
        "collisions": collisions,
        "websearch_problems": websearch_problems,
        "websearch_warnings": websearch_warnings,
    }


def _copy_file_deterministic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    src_mode = stat.S_IMODE(src.stat().st_mode)
    os.chmod(dst, 0o755 if (src_mode & 0o111) else 0o644)


def _export_tree_into_stage(
    root: Path,
    stage: Path,
    *,
    include_macos_plists: bool,
    redacted_out: list[dict[str, str]],
) -> dict:
    """Export sanitized Alfred preferences into stage dir and return manifest dict."""
    pref_stage = stage / "Alfred.alfredpreferences"
    pref_stage.mkdir(parents=True, exist_ok=True)

    # 1. preferences/ (normalized XML plists, skipping backups/temp)
    src_prefs = root / "preferences"
    if src_prefs.is_dir():
        for src in sorted(src_prefs.rglob("*")):
            if not src.is_file() or any(_is_excluded_name(p) for p in src.relative_to(src_prefs).parts):
                continue
            rel = src.relative_to(src_prefs)
            dst = pref_stage / "preferences" / rel
            if src.suffix.lower() == ".plist":
                parsed = _load_plist_file(src)
                if isinstance(parsed, dict):
                    parsed = sanitize_plist_dict(
                        parsed,
                        source_label=f"preferences/{rel}",
                        redacted_out=redacted_out,
                    )
                _dump_xml_plist(parsed, dst)
                os.chmod(dst, 0o644)
            else:
                _copy_file_deterministic(src, dst)

    # 2. snippets/, resources/, remote/
    for sub in ("snippets", "resources", "remote"):
        src_sub = root / sub
        if not src_sub.is_dir():
            continue
        for src in sorted(src_sub.rglob("*")):
            if not src.is_file() or any(_is_excluded_name(p) for p in src.relative_to(src_sub).parts):
                continue
            rel = src.relative_to(src_sub)
            dst = pref_stage / sub / rel
            if src.suffix.lower() == ".plist":
                parsed = _load_plist_file(src)
                if isinstance(parsed, dict):
                    parsed = sanitize_plist_dict(
                        parsed,
                        source_label=f"{sub}/{rel}",
                        redacted_out=redacted_out,
                    )
                _dump_xml_plist(parsed, dst)
                os.chmod(dst, 0o644)
            else:
                _copy_file_deterministic(src, dst)

    # 3. workflows/ (redact prefs.plist + info.plist variables/userconfigurationconfig)
    src_wfs = root / "workflows"
    if src_wfs.is_dir():
        for src in sorted(src_wfs.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(src_wfs)
            if any(_is_excluded_name(p) for p in rel.parts):
                continue
            dst = pref_stage / "workflows" / rel
            rel_posix = rel.as_posix()
            if src.name == "prefs.plist" and len(rel.parts) == 2:
                parsed = _load_plist_file(src)
                if not isinstance(parsed, dict):
                    raise RuntimeError(f"Unexpected non-dict workflow prefs.plist: {rel_posix}")
                sanitized = sanitize_plist_dict(
                    parsed,
                    source_label=f"workflows/{rel_posix}",
                    redacted_out=redacted_out,
                )
                _dump_xml_plist(sanitized, dst)
                os.chmod(dst, 0o644)
            elif src.name == "info.plist" and len(rel.parts) == 2:
                parsed = _load_plist_file(src)
                if not isinstance(parsed, dict):
                    raise RuntimeError(f"Unexpected non-dict workflow info.plist: {rel_posix}")
                sanitized = _sanitize_workflow_info(
                    parsed,
                    source_label=f"workflows/{rel_posix}",
                    redacted_out=redacted_out,
                )
                _dump_xml_plist(sanitized, dst)
                os.chmod(dst, 0o644)
            else:
                _copy_file_deterministic(src, dst)

    # 4. Optional macOS host plists + Spotlight #64/#65 slice
    last_build_number: int | str | None = None
    macos_dir = macos_preferences_dir()
    if include_macos_plists:
        mp_stage = stage / "macos-plists"
        mp_stage.mkdir(parents=True, exist_ok=True)
        alfred_plist = macos_dir / "com.runningwithcrayons.Alfred.plist"
        if alfred_plist.is_file():
            data = _load_plist_file(alfred_plist)
            if isinstance(data, dict):
                last_build_number = data.get("lastBuildNumber")
            _dump_xml_plist(data, mp_stage / "com.runningwithcrayons.Alfred.plist")
            os.chmod(mp_stage / "com.runningwithcrayons.Alfred.plist", 0o644)
        alfred_prefs_plist = macos_dir / "com.runningwithcrayons.Alfred-Preferences.plist"
        if alfred_prefs_plist.is_file():
            data = _load_plist_file(alfred_prefs_plist)
            if isinstance(data, dict):
                data = _sanitize_macos_prefs_plist(data)
            _dump_xml_plist(data, mp_stage / "com.runningwithcrayons.Alfred-Preferences.plist")
            os.chmod(mp_stage / "com.runningwithcrayons.Alfred-Preferences.plist", 0o644)
        spotlight = read_spotlight_hotkeys()
        sp_out = mp_stage / "spotlight-hotkeys.json"
        sp_out.write_text(json.dumps(spotlight, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(sp_out, 0o644)

    # 5. Deterministic shortcuts inventory
    inventory = collect_shortcuts_inventory(root)
    inv_out = stage / "shortcuts-inventory.json"
    inv_out.write_text(json.dumps(inventory, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(inv_out, 0o644)

    # 6. Compute deterministic total exported size (excluding manifest.json itself)
    backup_size_bytes = sum(f.stat().st_size for f in stage.rglob("*") if f.is_file())
    counts = inventory["counts"]
    sorted_redacted = sorted(redacted_out, key=lambda r: (r["source"], r["key"]))

    # Intentionally omit timestamps so unchanged exports yield 0 git diff.
    manifest = {
        "schema_version": 1,
        "alfred_last_build_number": last_build_number,
        "alfred_version": f"5 (build {last_build_number})" if last_build_number else "5",
        "hotkey": inventory["global_hotkey"],
        "spotlight_conflict": inventory["spotlight_conflict"],
        "spotlight_conflicts": inventory["spotlight_conflicts"],
        "custom_websearches_count": counts["custom_websearches"],
        "builtin_overrides_count": counts["builtin_overrides"],
        "snippets_count": counts["snippets"],
        "workflows_count": counts["workflows"],
        "workflow_bound_hotkeys_count": counts["workflow_bound_hotkeys"],
        "remote_pages_count": counts["remote_pages"],
        "shortcut_collisions_count": counts["collisions"],
        "websearch_warnings_count": counts["websearch_warnings"],
        "websearch_problems_count": counts["websearch_problems"],
        "redacted_secrets_count": len(sorted_redacted),
        "redacted_fields": sorted_redacted,
        "backup_size_bytes": backup_size_bytes,
    }
    mf_out = stage / "manifest.json"
    mf_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(mf_out, 0o644)
    return manifest


def _sync_stage_to_dest(stage: Path, dest: Path) -> None:
    """Replace dest contents with stage contents (preserving dest/.git if present)."""
    dest.mkdir(parents=True, exist_ok=True)
    for child in list(dest.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in stage.iterdir():
        target = dest / child.name
        if child.is_dir():
            shutil.copytree(child, target, symlinks=False)
        else:
            shutil.copy2(child, target)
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
    try:
        store = load_store(path)
    except Exception as exc:  # noqa: BLE001 - surfaced verbatim
        print(f"FAIL cannot read prefs: {exc}", file=sys.stderr)
        return 1
    sites = store["customSites"]
    ids = _sorted_ids(sites)
    problems, warnings = _analyze_websearch_sites(sites)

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


def cmd_shortcuts(args) -> int:
    root = alfred_preferences_root()
    if not root.is_dir():
        print(f"error: Alfred preferences directory not found: {root}", file=sys.stderr)
        return 1
    inv = collect_shortcuts_inventory(root)
    if args.json:
        print(json.dumps(inv, ensure_ascii=False, indent=2))
        return 0
    c = inv["counts"]
    print(f"Alfred prefs : {root}")
    print(f"Global hotkey: {inv['global_hotkey'] or '(unset)'}")
    sp64 = inv["spotlight"].get("64")
    sp65 = inv["spotlight"].get("65")
    if sp64:
        print(f"Spotlight #64: {sp64['shortcut']} ({'enabled' if sp64['enabled'] else 'disabled'})")
    if sp65:
        print(f"Finder Srch#65: {sp65['shortcut']} ({'enabled' if sp65['enabled'] else 'disabled'})")
    print(f"Conflict     : {'YES — ' + ', '.join(inv['spotlight_conflicts']) if inv['spotlight_conflict'] else 'no'}")
    print(
        f"Counts       : custom_ws={c['custom_websearches']} builtin_overrides={c['builtin_overrides']} "
        f"snippets={c['snippets']} workflows={c['workflows']} bound_hotkeys={c['workflow_bound_hotkeys']} "
        f"collisions={c['collisions']} ws_warnings={c['websearch_warnings']}"
    )
    if inv["bound_hotkeys"]:
        print("\nBound workflow hotkeys:")
        for hk in inv["bound_hotkeys"]:
            print(f"  {hk['shortcut']}  {hk['workflow']}")
    if inv["collisions"]:
        print("\nKeyword collisions:")
        for col in inv["collisions"]:
            owners = ", ".join(f"{o['kind']}:{o['name']}" for o in col["owners"])
            print(f"  {col['keyword']} (×{col['count']}): {owners}")
    if inv["websearch_warnings"]:
        print("\nWeb search warnings:")
        for w in inv["websearch_warnings"]:
            print(f"  warn: {w}")
    return 0


def cmd_export_backup(args) -> int:
    root = alfred_preferences_root()
    if not root.is_dir():
        print(f"error: Alfred preferences directory not found: {root}", file=sys.stderr)
        return 1
    dest = Path(args.dest).expanduser().resolve()
    include_macos_plists = not args.no_macos_plists
    redacted_out: list[dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="alfred-export-") as tmp_dir:
        stage = Path(tmp_dir) / "snapshot"
        stage.mkdir(parents=True, exist_ok=True)
        manifest = _export_tree_into_stage(
            root,
            stage,
            include_macos_plists=include_macos_plists,
            redacted_out=redacted_out,
        )
        leaks = scan_tree_for_secrets(stage)
        if leaks:
            payload = {"ok": False, "error": "unredacted_secrets_detected", "leaks": leaks}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("FAIL: unredacted secret pattern(s) detected; export aborted:", file=sys.stderr)
                for lk in leaks:
                    print(f"  {lk['file']} ({lk['pattern']})", file=sys.stderr)
            return 1
        if not args.dry_run:
            _sync_stage_to_dest(stage, dest)

    result = {"ok": True, "dry_run": bool(args.dry_run), "dest": str(dest), **manifest}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        verb = "DRY-RUN export" if args.dry_run else "Exported sanitized Alfred backup"
        print(f"{verb} → {dest}")
        print(
            f"  alfred={manifest['alfred_version']} hotkey={manifest['hotkey'] or '(unset)'} "
            f"spotlight_conflict={manifest['spotlight_conflict']}"
        )
        print(
            f"  custom_ws={manifest['custom_websearches_count']} workflows={manifest['workflows_count']} "
            f"snippets={manifest['snippets_count']} redacted={manifest['redacted_secrets_count']} "
            f"collisions={manifest['shortcut_collisions_count']} size={manifest['backup_size_bytes']} B"
        )
    return 0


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

    s = sub.add_parser("shortcuts", help="inventory Alfred hotkeys, keywords, snippets, Spotlight conflicts, and collisions")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_shortcuts)

    s = sub.add_parser("export-backup", help="export a deterministic, secret-redacted backup snapshot")
    s.add_argument("dest", help="destination directory for the exported snapshot")
    s.add_argument("--dry-run", action="store_true", help="validate and scan without writing destination")
    s.add_argument("--include-macos-plists", action="store_true", default=True, help="include macOS Alfred plists and Spotlight hotkeys (default)")
    s.add_argument("--no-macos-plists", action="store_true", help="skip macOS Alfred plists and Spotlight hotkeys")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_export_backup)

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
