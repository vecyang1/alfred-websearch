#!/usr/bin/env python3
"""Offline tests for alfred-websearch. They never touch the real Alfred prefs."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "alfred_websearch.py"
sys.path.insert(0, str(ROOT))
import alfred_websearch as aw  # noqa: E402


class AlfredWebsearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.prefs = self.dir / "prefs.plist"
        self.state = self.dir / "state"
        self.env = {**os.environ, aw.PREFS_ENV: str(self.prefs),
                    "ALFRED_WEBSEARCH_STATE_DIR": str(self.state),
                    "ALFRED_WEBSEARCH_RELOAD": "0"}
        self.write_prefs({
            "A0000000-0000-0000-0000-000000000001": {
                "enabled": True, "keyword": "g", "text": "Google",
                "url": "https://www.google.com/search?q={query}",
            },
        })

    def write_prefs(self, sites: dict) -> None:
        with open(self.prefs, "wb") as fh:
            plistlib.dump({"customSites": sites}, fh)

    def sites(self) -> dict:
        with open(self.prefs, "rb") as fh:
            return plistlib.load(fh)["customSites"]

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), *args],
                              capture_output=True, text=True, env=self.env)

    def add_jw(self, *extra: str) -> subprocess.CompletedProcess:
        return self.run_cli("add", "jw", "https://www.justwatch.com/us/search?q={query}",
                            "--name", "JustWatch (US)", *extra)

    # -- list / get ---------------------------------------------------------
    def test_list_json_and_plain(self) -> None:
        r = self.run_cli("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["sites"][0]["keyword"], "g")
        self.assertEqual(Path(data["prefs"]), self.prefs)
        plain = self.run_cli("list")
        self.assertIn("Google", plain.stdout)
        self.assertIn("KEYWORD", plain.stdout)

    def test_get_by_keyword_and_id_prefix_json(self) -> None:
        r = self.add_jw()
        self.assertEqual(r.returncode, 0, r.stderr)
        jw = next(v for v in self.sites().values() if v["keyword"] == "jw")
        got = self.run_cli("get", "jw", "--json")
        self.assertEqual(got.returncode, 0, got.stderr)
        entry = json.loads(got.stdout)
        self.assertEqual(entry["name"], "JustWatch (US)")
        self.assertTrue(entry["enabled"])
        self.assertTrue(entry["has_query_placeholder"])
        by_id = self.run_cli("get", jw["keyword"], "--json")  # keyword round trip
        self.assertEqual(json.loads(by_id.stdout)["keyword"], "jw")
        missing = self.run_cli("get", "nope")
        self.assertEqual(missing.returncode, 1)

    # -- add / replace ------------------------------------------------------
    def test_add_creates_entry_backup_and_log(self) -> None:
        before = self.prefs.read_bytes()
        r = self.add_jw()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ADDED", r.stdout)
        sites = self.sites()
        self.assertEqual(len(sites), 2)  # existing g kept, jw added
        jw = next(v for v in sites.values() if v["keyword"] == "jw")
        self.assertEqual(jw["url"], "https://www.justwatch.com/us/search?q={query}")
        self.assertEqual(jw["text"], "JustWatch (US)")
        self.assertTrue(jw["enabled"])
        backups = list((self.state / "backups").glob("prefs-*.plist"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)
        log = (self.state / "changes.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(log[-1])["action"], "add")
        self.assertEqual(json.loads(log[-1])["keyword"], "jw")
        plutil = subprocess.run(["plutil", "-lint", str(self.prefs)], capture_output=True)
        self.assertEqual(plutil.returncode, 0)

    def test_duplicate_keyword_refused_then_replace_keeps_id(self) -> None:
        self.assertEqual(self.add_jw().returncode, 0)
        site_id = next(k for k, v in self.sites().items() if v["keyword"] == "jw")
        refused = self.add_jw()
        self.assertEqual(refused.returncode, 2)
        self.assertIn("already exists", refused.stderr)

        replaced = self.run_cli("add", "jw", "https://www.justwatch.com/de/search?q={query}",
                                "--name", "JustWatch DE", "--replace")
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        self.assertIn("UPDATED", replaced.stdout)
        sites = self.sites()
        self.assertEqual(len(sites), 2)
        self.assertEqual(sites[site_id]["url"], "https://www.justwatch.com/de/search?q={query}")
        self.assertEqual(sites[site_id]["text"], "JustWatch DE")

    def test_duplicate_keyword_case_insensitive_collision(self) -> None:
        self.assertEqual(self.add_jw().returncode, 0)
        r = self.run_cli("add", "JW", "https://example.com/?q={query}")
        self.assertEqual(r.returncode, 2)

    # -- validation ---------------------------------------------------------
    def test_invalid_inputs_do_not_write(self) -> None:
        before = self.prefs.read_bytes()
        for args in (
            ("add", "jw", "https://example.com/search"),
            ("add", "jw", "ftp://example.com/?q={query}"),
            ("add", "jw x", "https://example.com/?q={query}"),
            ("add", "", "https://example.com/?q={query}"),
        ):
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, 1, (args, r.stdout, r.stderr))
        self.assertEqual(self.prefs.read_bytes(), before)
        self.assertFalse((self.state / "backups").exists())

    # -- remove -------------------------------------------------------------
    def test_remove_requires_yes(self) -> None:
        self.assertEqual(self.add_jw().returncode, 0)
        refused = self.run_cli("remove", "jw")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("jw", self.sites()[next(k for k, v in self.sites().items() if v["keyword"] == "jw")]["keyword"])
        done = self.run_cli("remove", "jw", "--yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(any(v["keyword"] == "jw" for v in self.sites().values()))
        self.assertEqual(len(self.sites()), 1)

    # -- doctor -------------------------------------------------------------
    def test_doctor_verifies_keyword_state(self) -> None:
        self.assertEqual(self.add_jw().returncode, 0)
        ok = self.run_cli("doctor", "jw", "--json")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        report = json.loads(ok.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["entry_count"], 2)
        self.assertEqual(self.run_cli("doctor", "nope").returncode, 1)

        sites = self.sites()
        for v in sites.values():
            if v["keyword"] == "jw":
                v["enabled"] = False
        self.write_prefs(sites)
        disabled = self.run_cli("doctor", "jw", "--json")
        self.assertEqual(disabled.returncode, 1)
        self.assertTrue(any("disabled" in p for p in json.loads(disabled.stdout)["problems"]))

    def test_doctor_warns_duplicates_but_does_not_fail(self) -> None:
        sites = self.sites()
        sites["B0000000-0000-0000-0000-000000000002"] = {
            "enabled": True, "keyword": "g", "text": "Google 2",
            "url": "https://www.google.com/search?q={query}",
        }
        self.write_prefs(sites)
        r = self.run_cli("doctor", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertTrue(any("duplicate keyword 'g'" in w for w in report["warnings"]))

    # -- reload must be opt-in and disabled under test env ------------------
    def test_reload_disabled_by_env(self) -> None:
        r = self.run_cli("reload")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped", r.stdout)


class AlfredShortcutsAndBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "Alfred.alfredpreferences"
        self.macos_prefs = self.dir / "macos-prefs"
        self.macos_prefs.mkdir(parents=True)
        self.dest = self.dir / "snapshot"
        self.env = {
            **os.environ,
            aw.ROOT_ENV: str(self.root),
            aw.MACOS_PREFS_ENV: str(self.macos_prefs),
            "ALFRED_WEBSEARCH_RELOAD": "0",
        }
        # Remove PREFS_ENV if inherited so ROOT_ENV drives resolution.
        self.env.pop(aw.PREFS_ENV, None)
        self._build_fixture()

    def _dump_plist(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)

    def _build_fixture(self) -> None:
        # Custom web search with keyword 'ex'
        self._dump_plist(self.root / "preferences/features/websearch/prefs.plist", {
            "customSites": {
                "10000000-0000-0000-0000-000000000001": {
                    "enabled": True, "keyword": "ex", "text": "Example",
                    "url": "https://example.com/search?q={query}",
                },
            },
        })
        # Built-in websearch override using same keyword 'ex' (collision!)
        self._dump_plist(self.root / "preferences/features/websearch/images/prefs.plist", {
            "keyword": "ex",
        })
        # Global hotkey Cmd+Space (49, 1048576)
        self._dump_plist(self.root / "preferences/local/deadbeef/hotkey/prefs.plist", {
            "default": {"key": 49, "mod": 1048576, "string": " "},
        })
        # Leftover backup file that must be excluded
        (self.root / "preferences/local/deadbeef/hotkey/prefs.plist.bak-20260101").write_text("stale", encoding="utf-8")
        # Snippet
        self._dump_plist(self.root / "snippets/Demo/info.plist", {
            "snippetkeywordprefix": ";", "snippetkeywordsuffix": "",
        })
        (self.root / "snippets/Demo/hi.json").write_text(
            json.dumps({"alfredsnippet": {"name": "Hi", "keyword": "hi", "snippet": "hello", "uid": "u1"}}),
            encoding="utf-8",
        )
        # Resources & remote
        res_dir = self.root / "resources"
        res_dir.mkdir(parents=True)
        (res_dir / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self._dump_plist(self.root / "remote/pages/pages.data", {"pages": ["P1"]})
        # Workflow with secrets in prefs.plist and bound hotkey + keyword
        wf = self.root / "workflows/user.workflow.DEMO"
        self._dump_plist(wf / "info.plist", {
            "name": "Demo Workflow",
            "bundleid": "com.example.demo",
            "variables": {"endpoint": "https://api.example.com", "service_token": "tok_abc123456"},
            "userconfigurationconfig": [
                {"variable": "search_keyword", "config": {"default": "dm"}},
                {"variable": "api_key", "config": {"default": ""}},
            ],
            "objects": [
                {"type": "alfred.workflow.input.keyword", "config": {"keyword": "{var:search_keyword}"}},
                {"type": "alfred.workflow.trigger.hotkey", "config": {"hotkey": 46, "hotmod": 1048576 | 524288, "hotstring": "M", "action": 0}},
                {"type": "alfred.workflow.trigger.hotkey", "config": {"action": 0}},
            ],
        })
        # Synthetic placeholder secrets (not real credentials)
        self._dump_plist(wf / "prefs.plist", {
            "openai_api_key": "sk-proj-" + "A" * 32,
            "api_key": "tiny_" + "B" * 24,
            "APP_ID": "0123456789abcdef0123456789abcdef",
            "gpt_model": "gpt-4o",
            "search_keyword": "dm",
        })
        (wf / "__pycache__").mkdir()
        (wf / "__pycache__/junk.pyc").write_bytes(b"\x00")
        (wf / "run.log").write_text("log", encoding="utf-8")
        # Excluded sensitive/volatile directories outside Alfred.alfredpreferences
        # (and nested mocks if present)
        for bad in ("Workflow Data", "Databases"):
            (self.root / bad).mkdir(parents=True)
            (self.root / bad / "secret.json").write_text("skip", encoding="utf-8")
        (self.root / "powerpack.TEST.dat").write_bytes(b"license")
        # macOS plists
        self._dump_plist(self.macos_prefs / "com.runningwithcrayons.Alfred.plist", {
            "lastBuildNumber": 2290, "skipOnboardingV5": True,
        })
        self._dump_plist(self.macos_prefs / "com.runningwithcrayons.Alfred-Preferences.plist", {
            "themeEditorBackground": "Demo.heic",
            "NSOSPLastRootDirectory": b"bookmark",
            "NSWindow Frame alfredprefswindow": "0 0 800 600",
            "lastFeatureTS": 12345,
        })
        self._dump_plist(self.macos_prefs / "com.apple.symbolichotkeys.plist", {
            "AppleSymbolicHotKeys": {
                "64": {"enabled": True, "value": {"parameters": [32, 49, 524288]}},  # Option+Space
                "65": {"enabled": False, "value": {"parameters": [32, 49, 1572864]}},
            },
        })

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), *args],
                              capture_output=True, text=True, env=self.env)

    def test_shortcuts_decodes_hotkeys_and_collisions(self) -> None:
        r = self.run_cli("shortcuts", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = json.loads(r.stdout)
        self.assertEqual(inv["global_hotkey"], "⌘Space")
        self.assertEqual(inv["spotlight"]["64"]["shortcut"], "⌥Space")
        self.assertFalse(inv["spotlight_conflict"])
        self.assertEqual(inv["counts"]["custom_websearches"], 1)
        self.assertEqual(inv["counts"]["snippets"], 1)
        self.assertEqual(inv["snippets"][0]["keyword"], ";hi")
        self.assertEqual(inv["counts"]["workflow_bound_hotkeys"], 1)
        self.assertEqual(inv["bound_hotkeys"][0]["shortcut"], "⌥⌘M")
        self.assertEqual(inv["counts"]["workflow_unbound_hotkey_triggers"], 1)
        self.assertEqual(inv["counts"]["collisions"], 1)
        self.assertEqual(inv["collisions"][0]["keyword"], "ex")
        self.assertEqual(inv["workflows"][0]["keywords"], ["dm"])

        # Flip Spotlight #64 to Cmd+Space and confirm conflict detected
        self._dump_plist(self.macos_prefs / "com.apple.symbolichotkeys.plist", {
            "AppleSymbolicHotKeys": {
                "64": {"enabled": True, "value": {"parameters": [32, 49, 1048576]}},
            },
        })
        conflict = json.loads(self.run_cli("shortcuts", "--json").stdout)
        self.assertTrue(conflict["spotlight_conflict"])

    def test_export_backup_redacts_secrets_excludes_junk_and_is_idempotent(self) -> None:
        # Dry run must not create destination
        dry = self.run_cli("export-backup", str(self.dest), "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(self.dest.exists())
        self.assertTrue(json.loads(dry.stdout)["dry_run"])

        # Real export
        r1 = self.run_cli("export-backup", str(self.dest), "--json")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        mf1 = json.loads(r1.stdout)
        self.assertTrue(mf1["ok"])
        self.assertEqual(mf1["alfred_last_build_number"], 2290)
        self.assertEqual(mf1["redacted_secrets_count"], 4)

        # Excluded artifacts must not appear
        self.assertFalse((self.dest / "Alfred.alfredpreferences/Workflow Data").exists())
        self.assertFalse((self.dest / "Alfred.alfredpreferences/Databases").exists())
        self.assertFalse((self.dest / "Alfred.alfredpreferences/powerpack.TEST.dat").exists())
        self.assertFalse((self.dest / "Alfred.alfredpreferences/preferences/local/deadbeef/hotkey/prefs.plist.bak-20260101").exists())
        self.assertFalse((self.dest / "Alfred.alfredpreferences/workflows/user.workflow.DEMO/__pycache__").exists())
        self.assertFalse((self.dest / "Alfred.alfredpreferences/workflows/user.workflow.DEMO/run.log").exists())

        # Secret fields redacted, non-secret fields preserved
        wf_prefs = plistlib.loads((self.dest / "Alfred.alfredpreferences/workflows/user.workflow.DEMO/prefs.plist").read_bytes())
        self.assertEqual(wf_prefs["openai_api_key"], aw.REDACTED_SENTINEL)
        self.assertEqual(wf_prefs["api_key"], aw.REDACTED_SENTINEL)
        self.assertEqual(wf_prefs["APP_ID"], aw.REDACTED_SENTINEL)
        self.assertEqual(wf_prefs["gpt_model"], "gpt-4o")
        self.assertEqual(wf_prefs["search_keyword"], "dm")
        wf_info = plistlib.loads((self.dest / "Alfred.alfredpreferences/workflows/user.workflow.DEMO/info.plist").read_bytes())
        self.assertEqual(wf_info["variables"]["service_token"], aw.REDACTED_SENTINEL)
        self.assertEqual(wf_info["variables"]["endpoint"], "https://api.example.com")

        # Volatile macOS UI keys stripped
        mp = plistlib.loads((self.dest / "macos-plists/com.runningwithcrayons.Alfred-Preferences.plist").read_bytes())
        self.assertEqual(mp["themeEditorBackground"], "Demo.heic")
        self.assertNotIn("NSOSPLastRootDirectory", mp)
        self.assertNotIn("NSWindow Frame alfredprefswindow", mp)
        self.assertNotIn("lastFeatureTS", mp)

        # Idempotent re-export produces identical manifest bytes
        manifest_before = (self.dest / "manifest.json").read_bytes()
        r2 = self.run_cli("export-backup", str(self.dest), "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual((self.dest / "manifest.json").read_bytes(), manifest_before)

    def test_export_backup_fails_closed_on_unredacted_script_secret(self) -> None:
        wf = self.root / "workflows/user.workflow.DEMO"
        (wf / "helper.py").write_text('TOKEN = "sk-proj-' + "Z" * 30 + '"\n', encoding="utf-8")
        r = self.run_cli("export-backup", str(self.dest), "--json")
        self.assertEqual(r.returncode, 1)
        payload = json.loads(r.stdout)
        self.assertEqual(payload["error"], "unredacted_secrets_detected")
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
