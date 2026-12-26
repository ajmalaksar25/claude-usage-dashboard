"""What a user hits outside the author's machine: other apps, other profiles, installs, other web pages."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from helpers import M, asst, index, reset_pricing, write_jsonl

import ccm
import cli
import dashboard
import indexer


class TempDirTest(unittest.TestCase):
    def setUp(self):
        reset_pricing()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.db = self.d / "usage.db"
        self.acct = [{"name": "personal", "root": self.d / "projects", "priority": 20}]


class IndexTest(TempDirTest):
    def test_unknown_entrypoint_is_counted_and_filterable(self):
        write_jsonl(self.d / "projects" / "p" / "s.jsonl", [
            asst("2026-10-01T10:00:00.000Z", "s1", "a", inp=M, entrypoint="cli", version="2.1.1"),
            asst("2026-10-01T10:00:01.000Z", "s2", "b", inp=M, entrypoint="some-future-app", version="9.0.0"),
        ])
        index(self.db, self.acct)
        with mock.patch.object(dashboard, "DB_PATH", self.db):
            dashboard.invalidate_cache()
            http = TestClient(dashboard.app, base_url="http://127.0.0.1")
            every = http.get("/api/summary").json()
            one = http.get("/api/summary?entrypoint=some-future-app").json()
        self.assertEqual((every["msgs"], one["msgs"]), (2, 1))

    def test_malformed_record_does_not_drop_the_file(self):
        write_jsonl(self.d / "projects" / "p" / "s.jsonl", [
            asst("2026-10-01T10:00:00.000Z", "s1", "a", inp=M),
            {"type": "assistant", "message": "not an object"},
            {"type": "cost-state", "sessionId": "s1", "startTime": "soon"},
        ])
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(index(self.db, self.acct)["rows_total"], 1)

    def test_every_claude_profile_is_discovered(self):
        for name in (".claude", ".claude-work", ".claude-client2"):
            (self.d / name / "projects").mkdir(parents=True)
        roots = [(self.d / ".claude-work" / "projects", "work", 40), (self.d / ".claude" / "projects", "personal", 10)]
        with mock.patch.object(indexer, "ACCOUNT_ROOTS", roots), \
                mock.patch.object(indexer, "ACCOUNTS_FILE", self.d / "none.json"), \
                mock.patch.object(Path, "home", return_value=self.d):
            found = indexer.discover_accounts(include_tools=False)
        self.assertEqual(sorted(a["name"] for a in found), ["client2", "personal", "work"])


class InstallTest(TempDirTest):
    def test_installed_copy_keeps_history_outside_site_packages(self):
        pkg = self.d / "site-packages"
        pkg.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_USAGE_DB"}
        with mock.patch.object(cli, "__file__", str(pkg / "cli.py")), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(Path, "home", return_value=self.d):
            self.assertEqual(cli.db_path(None), self.d / ".claude-usage" / "usage.db")
            (pkg / "usage.db").touch()  # an older install's database stays in use
            self.assertEqual(cli.db_path(None).resolve(), (pkg / "usage.db").resolve())

    def test_database_folder_is_not_listed_as_a_profile(self):
        (self.d / ".claude-usage").mkdir()
        with mock.patch.dict(os.environ, {"CCM_HOME": str(self.d)}):
            self.assertEqual(ccm.discover_profiles(), [])

    def test_cp1252_console_does_not_crash_on_a_project_name(self):
        write_jsonl(self.d / "projects" / "p" / "s.jsonl",
                    [asst("2026-10-01T10:00:00.000Z", "s1", "a", inp=M, cwd="/work/\u65e5\u672c")])
        index(self.db, self.acct)
        out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(indexer, "discover_accounts", return_value=self.acct), \
                mock.patch.object(indexer.pricing, "sync", return_value={}):
            self.assertEqual(cli.main(["--db", str(self.db), "projects"]), 0)

    def test_cli_today_uses_the_configured_time_zone(self):
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_TZ": "Pacific/Kiritimati"}):
            self.assertEqual(cli.resolve_window("today"), dashboard._resolve_window("today", None, None))
            self.assertIn("T10:00:00", cli.resolve_window("today")[0])  # UTC+14 midnight


class LocalOnlyTest(unittest.TestCase):
    def setUp(self):
        self.http = TestClient(dashboard.app, base_url="http://127.0.0.1:8765")

    def test_foreign_host_is_refused(self):  # DNS rebinding
        self.assertEqual(self.http.get("/api/meta", headers={"host": "evil.example"}).status_code, 400)

    def test_other_sites_cannot_read(self):
        for origin, allowed in (("https://evil.example", None), ("null", None),
                                ("http://localhost:3000", "http://localhost:3000")):
            r = self.http.get("/api/meta", headers={"origin": origin})
            self.assertEqual(r.headers.get("access-control-allow-origin"), allowed, origin)

    def test_other_sites_cannot_write(self):
        with mock.patch.object(dashboard, "_run_ccm") as run:
            for origin in ("https://evil.example", "null"):
                r = self.http.post("/api/profiles/init_shared?from=default", headers={"origin": origin})
                self.assertEqual(r.status_code, 403)
            run.assert_not_called()
            run.return_value = {"ok": True}
            r = self.http.post("/api/profiles/init_shared", headers={"origin": "http://127.0.0.1:8765"})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
