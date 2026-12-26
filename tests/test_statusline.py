"""`claude-usage statusline`: one line for Claude Code, from its stdin JSON plus today's indexed cost."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import M, asst
from test_cli_fresh import CliBase

import cli
import indexer

NOW = datetime.now(timezone.utc)


def epoch(local: str) -> int:
    """Epoch seconds of an ISO time with offset."""
    return int(datetime.fromisoformat(local).timestamp())


class StatuslineTest(CliBase):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CLAUDE_USAGE_TZ": "Asia/Kolkata"})
        p.start()
        self.addCleanup(p.stop)
        self.add("a", asst(NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "s1", "m1", inp=M))  # $2 at seed rates
        self.run_cli("summary")

    def line(self, stdin) -> str:
        raw = stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["statusline"])
        self.assertEqual((code, err.getvalue()), (0, ""))
        return out.getvalue()

    def test_every_part(self):
        today = NOW.astimezone(cli.get_tz()).replace(hour=23, minute=30, second=0)
        later = today + timedelta(days=3)
        got = self.line({"session_id": "s1", "cost": {"total_cost_usd": 0.5},
                         "rate_limits": {"five_hour": {"used_percentage": 23.5, "resets_at": int(today.timestamp())},
                                         "seven_day": {"used_percentage": 41.2, "resets_at": int(later.timestamp())}}})
        self.assertEqual(got, f"today $2.00 | session $0.50 | 5h 24% (resets 23:30) | "
                              f"week 41% (resets {later:%a} 23:30)\n")

    def test_missing_data_is_left_out(self):
        self.assertEqual(self.line({"cost": {"total_cost_usd": 0}}), "today $2.00 | session $0.00\n")
        self.assertEqual(self.line({"rate_limits": {"seven_day": {"used_percentage": 7}}}),
                         "today $2.00 | week 7%\n")
        self.assertEqual(self.line({"rate_limits": {"five_hour": {"resets_at": 1}}}), "today $2.00\n")

    def test_bad_input(self):
        for raw in (b"", b"not json", b"[1]", b"null", b"\xff\xfe", b'{"cost": 3, "rate_limits": []}',
                    b'{"cost": {"total_cost_usd": "1"}}', b'{"cost": {"total_cost_usd": NaN}}',
                    b'{"rate_limits": {"five_hour": null, "seven_day": {"used_percentage": true}}}', b"[" * 100_000):
            with self.subTest(raw[:40]):
                self.assertEqual(self.line(raw), "today $2.00\n")

    def test_byte_order_mark(self):
        self.assertIn("session $1.00", self.line(b'\xef\xbb\xbf{"cost": {"total_cost_usd": 1}}'))

    def test_a_silly_reset_time_keeps_the_percentage(self):
        got = self.line({"rate_limits": {"five_hour": {"used_percentage": 1, "resets_at": 1e30}}})
        self.assertEqual(got, "today $2.00 | 5h 1%\n")

    def test_new_data_counts_without_fetching_prices(self):
        self.add("b", asst(NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "s2", "m2", inp=M))
        with mock.patch.object(indexer.pricing, "sync", side_effect=AssertionError("network")):
            self.assertEqual(self.line({}), "today $4.00\n")

    def test_usage_estimates_wait_for_a_report(self):
        """A gateway that drops usage: estimating is slow, so the next full refresh does it."""
        self.add("b", asst(NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "s1", "m2"))  # no usage
        with mock.patch.object(indexer, "estimate_usage", side_effect=AssertionError("estimated")):
            self.assertEqual(self.line({}), "today $2.00\n")
        with mock.patch.object(indexer, "estimate_usage", wraps=indexer.estimate_usage) as est:
            self.run_cli("summary")
            self.run_cli("summary")
        self.assertEqual(est.call_count, 1)

    def test_does_not_wait_for_another_refresh(self):
        self.add("b", asst(NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "s2", "m2", inp=M))
        with indexer.refresh_lock(self.db):
            self.assertEqual(self.line({}), "today $2.00\n")

    def test_no_index_yet(self):
        """The first index can take a while: the status line does not do it, and shows no made-up $0."""
        self.db = self.d / "new.db"
        os.environ["CLAUDE_USAGE_DB"] = str(self.db)  # put back by the patch in setUp
        with mock.patch.object(indexer, "_process_file", side_effect=AssertionError("indexed")):
            self.assertEqual(self.line({"cost": {"total_cost_usd": 1}}), "session $1.00\n")
        self.assertFalse(self.db.exists())

    def test_broken_database(self):
        self.db = self.d / "bad.db"
        os.environ["CLAUDE_USAGE_DB"] = str(self.db)  # put back by the patch in setUp
        self.db.write_bytes(b"not a database" * 100)
        self.assertEqual(self.line({"cost": {"total_cost_usd": 1}}), "session $1.00\n")

    def test_starts_without_the_network_modules(self):
        """They take about 0.4s to import on a slow Windows machine."""
        code = ("import sys, cli, indexer, billing; cli.get_tz(); "
                "sys.exit(' '.join(m for m in ('urllib.request', 'http.client', 'fastapi') if m in sys.modules) or 0)")
        run = subprocess.run([sys.executable, "-c", code], cwd=Path(cli.__file__).parent, capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_run_by_hand_does_not_wait_for_input(self):
        tty = mock.Mock(**{"isatty.return_value": True, "buffer.read.side_effect": AssertionError("read")})
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", tty), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["statusline"]), 0)
        self.assertEqual(out.getvalue(), "today $2.00\n")


if __name__ == "__main__":
    unittest.main()
