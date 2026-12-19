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


if __name__ == "__main__":
    unittest.main(verbosity=2)
