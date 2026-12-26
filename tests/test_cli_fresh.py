"""CLI reports pick up new transcript data by themselves, incrementally and safely.

Everything runs in a temp dir: transcripts, DB and HOME. No network, no real ~/.claude*."""
import contextlib
import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from helpers import M, asst, index, reset_pricing, write_jsonl

import cli
import indexer

ROOT = Path(__file__).resolve().parent.parent


class CliBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.db = self.d / "usage.db"
        self.projects = self.d / "projects"
        self.projects.mkdir()
        acct = [{"name": "personal", "root": self.projects, "priority": 1}]
        for p in (mock.patch.object(indexer, "discover_accounts", return_value=acct),
                  mock.patch.object(indexer.pricing, "sync", return_value={}),
                  mock.patch.dict(os.environ, {"CLAUDE_USAGE_DB": str(self.db)})):
            p.start()
            self.addCleanup(p.stop)
        reset_pricing()

    def add(self, name, *recs):
        write_jsonl(self.projects / "p" / f"{name}.jsonl", list(recs))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv])
        return code, out.getvalue(), err.getvalue()


class FreshTest(CliBase):
    def test_report_indexes_new_data_without_a_refresh(self):
        self.add("a", asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M))
        code, out, _ = self.run_cli("summary")  # no database yet
        self.assertEqual(code, 0)
        self.assertIn("Messages          1\n", out)
        self.add("b", asst("2026-10-01T11:00:00.000Z", "s2", "m2", inp=M))
        self.assertIn("Messages          2\n", self.run_cli("summary")[1])

    def test_a_database_named_by_hand_is_only_read(self):
        """A backup must not gain today's transcripts because someone looked at it."""
        self.add("a", asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M))
        self.run_cli("summary")
        self.add("b", asst("2026-10-01T11:00:00.000Z", "s2", "m2", inp=M))
        for report in ("summary", "statusline"):
            self.run_cli("--db", str(self.db), report)
        self.assertIn("Messages          1\n", self.run_cli("--db", str(self.db), "summary")[1])
        self.assertIn("Messages          2\n", self.run_cli("summary")[1])

    def test_unchanged_files_are_not_read_again(self):
        self.add("a", asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M))
        self.run_cli("summary")
        with mock.patch.object(indexer, "_process_file", side_effect=AssertionError("re-read")) as read:
            code, _, err = self.run_cli("models")
        self.assertEqual((code, err, read.call_count), (0, "", 0))

    def test_tool_calls_stay_fresh_once_they_were_indexed(self):
        def use(mid, tid):
            r = asst("2026-10-01T10:00:00.000Z", "s1", mid, inp=1)
            r["message"]["content"] = [{"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": "/x"}}]
            return r
        self.add("a", use("m1", "t1"))
        self.run_cli("refresh", "--all")
        self.add("b", use("m2", "t2"))
        self.assertRegex(self.run_cli("tools")[1], r"Read +2")

    def test_a_refresh_already_running_is_not_an_error_for_a_report(self):
        self.add("a", asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M))
        self.run_cli("summary")
        self.add("b", asst("2026-10-01T11:00:00.000Z", "s2", "m2", inp=M))
        with indexer.refresh_lock(self.db), mock.patch.object(indexer, "LOCK_WAIT_S", 0):
            code, out, err = self.run_cli("summary")
        self.assertEqual(code, 0)
        self.assertIn("Messages          1\n", out)  # what is there, and it says so
        self.assertIn("could not refresh", err)

    def test_a_file_that_cannot_be_read_is_reported(self):
        self.add("a", asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M))
        with mock.patch.object(indexer, "_process_file", side_effect=OSError("denied")):
            code, _, err = self.run_cli("summary")
        self.assertEqual(code, 0)
        self.assertIn("1 file(s)", err)

    def test_an_interrupted_first_pass_resumes_where_it_stopped(self):
        for n in ("a", "b"):
            self.add(n, asst("2026-10-01T10:00:00.000Z", "s1", n, inp=M))
        real, done = indexer._process_file, []

        def stop_on_second(conn, jf, *a, **k):
            if done:
                self.addCleanup(conn.close)  # a real interrupt ends the process; Windows needs it closed here
                raise KeyboardInterrupt
            done.append(jf)
            return real(conn, jf, *a, **k)

        with mock.patch.object(indexer, "_process_file", stop_on_second), self.assertRaises(KeyboardInterrupt):
            index(self.db, indexer.discover_accounts())
        self.assertEqual(index(self.db, indexer.discover_accounts())["files_changed"], 1)


class MachineOutputTest(CliBase):
    def setUp(self):
        super().setUp()
        r = asst("2026-10-01T10:00:00.000Z", "s1", "m1", inp=M, out=10, cwd="/work/\u65e5\u672c, inc")
        r["message"]["content"] = [{"type": "tool_use", "id": "t1", "name": "Read",
                                    "input": {"file_path": "/very/long/" + "x" * 80}}]
        self.add("a", r)
        self.run_cli("refresh", "--all")

    KEYS = {
        "summary": ["cost_usd", "tokens", "input_tokens", "output_tokens", "messages", "sessions", "projects",
                    "tool_calls", "tool_errors"],
        "projects": ["project", "messages", "sessions", "tokens", "cost_usd"],
        "models": ["model", "messages", "tokens", "cost_usd"],
        "accounts": ["account", "messages", "projects", "tokens", "cost_usd"],
        "tools": ["tool", "uses", "errors"],
        "calls": ["ts", "tool", "detail", "project", "is_error"],
    }

    def test_json_and_csv_of_every_report(self):
        for cmd, keys in self.KEYS.items():
            with self.subTest(cmd):
                code, out, err = self.run_cli(cmd, "--json")
                data = json.loads(out)
                row = data if cmd == "summary" else data[0]
                self.assertEqual((code, err, list(row)), (0, "", keys))
                code, out, err = self.run_cli(cmd, "--csv")
                rows = list(csv.reader(io.StringIO(out)))
                self.assertEqual((code, err, rows[0], len(rows)), (0, "", keys, 2))
                self.assertEqual(rows[1], ["" if v is None else str(v) for v in row.values()])

    def test_numbers_are_numbers_and_text_is_whole(self):
        s = json.loads(self.run_cli("summary", "--json")[1])
        self.assertEqual((s["messages"], s["tokens"], s["tool_calls"], s["tool_errors"]), (1, M + 10, 1, 0))
        self.assertIsInstance(s["cost_usd"], float)
        self.assertEqual(json.loads(self.run_cli("projects", "--json")[1])[0]["project"], "\u65e5\u672c, inc")
        self.assertEqual(len(json.loads(self.run_cli("calls", "--json")[1])[0]["detail"]), 91)  # not truncated

    def test_nothing_in_the_window(self):
        self.assertEqual(self.run_cli("models", "--json", "-w", "today")[1].strip(), "[]")
        self.assertEqual(self.run_cli("models", "--csv", "-w", "today")[1], "model,messages,tokens,cost_usd\n")

    def test_csv_is_utf8_on_a_cp1252_console(self):
        raw = io.BytesIO()
        with mock.patch.object(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", newline="\n")):
            cli.main(["projects", "--csv"])
            sys.stdout.flush()
            self.assertIn("\u65e5\u672c, inc", raw.getvalue().decode("utf-8"))


class ConcurrentTest(unittest.TestCase):
    def test_two_runs_at_once_count_every_message_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for i in range(150):
                write_jsonl(d / ".claude" / "projects" / "p" / f"{i}.jsonl",
                            [asst("2026-10-01T10:00:00.000Z", f"s{i}", f"m{i}-{j}", inp=10, out=1) for j in range(5)]
                            + [asst("2026-10-01T10:00:00.000Z", "shared", "dup", inp=10, out=1)])
            # fresh cached prices: nothing is fetched
            (d / "pricing.json").write_text(json.dumps(
                {"fetched_at": datetime.now(timezone.utc).isoformat(), "prices": {}}))
            env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "CODEX_HOME": "", "PI_CODING_AGENT_DIR": "",
                   "CLAUDE_USAGE_DB": str(d / "usage.db")}
            cmd = [sys.executable, str(ROOT / "cli.py"), "summary"]
            runs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
            for p in runs:
                out, err = p.communicate(timeout=120)
                self.assertEqual((p.returncode, err), (0, b""))
                self.assertIn(b"Messages          751", out)
            conn = sqlite3.connect(d / "usage.db")
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*), SUM(input_tokens), SUM(output_tokens) FROM messages")
                                 .fetchone(), (751, 7510, 751))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
