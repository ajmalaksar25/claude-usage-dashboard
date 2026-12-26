"""claude-usage: the dashboard's numbers, in your terminal.

Same SQLite database, same filters (window / account / project), no browser
and no server. Every report first indexes what is new in your ~/.claude*/projects
logs (unchanged files are not read again).

    claude-usage                      headline numbers (all time)
    claude-usage summary -w 1m        headline numbers, last month
    claude-usage projects -w 1w       top projects this week
    claude-usage models               tokens + cost per model
    claude-usage accounts             per-account rollup
    claude-usage tools                tool usage        (needs: refresh --all)
    claude-usage calls -n 20          latest tool calls (needs: refresh --all)
    claude-usage refresh --all        re-index logs incl. tool calls
    claude-usage statusline           one line for Claude Code's status line
    claude-usage dash                 launch the web dashboard (auto-refreshing)

Every report takes --json or --csv for scripts.
Filters compose: `claude-usage tools -w 1m -a work -p myproject`.
DB resolution (CLI and dashboard): --db flag > CLAUDE_USAGE_DB env > usage.db next to this file
> ~/.claude-usage/usage.db (used when installed as a package).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, time, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

WINDOWS = {"today": 0, "1w": 7, "15d": 15, "1m": 30, "3m": 90, "6m": 180, "1y": 365}

TOKEN_SUM = "input_tokens+output_tokens+cache_5m_write+cache_1h_write+cache_read"


# ---------- time zone ----------

@lru_cache(maxsize=32)
def _zone(name: str) -> tzinfo:
    return ZoneInfo(name.lstrip(":"))


@lru_cache(maxsize=1)
def _system_tz() -> tzinfo:
    cands = [os.environ["TZ"]] if os.environ.get("TZ") else []
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            cands.append(link.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    if os.name == "nt":
        import tzlocal
        cands.append(tzlocal.get_localzone_name())
    for c in cands:
        try:
            return _zone(c)
        except Exception:
            continue
    return datetime.now().astimezone().tzinfo  # fixed offset: no DST, last resort


def get_tz() -> tzinfo:
    """The one zone every bucket and date bound uses: env > config.json > system."""
    from billing import load_config
    name = os.environ.get("CLAUDE_USAGE_TZ") or load_config().get("timezone")
    if name:
        try:
            return _zone(str(name))
        except Exception:
            pass
    return _system_tz()


def today_bounds(tz: tzinfo | None = None) -> tuple[str, str]:
    """This local day as UTC ISO bounds."""
    tz = tz or get_tz()
    day = datetime.now(tz).date()
    return tuple(datetime.combine(d, time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
                 for d in (day, day + timedelta(days=1)))


# ------------------------------------------------------------------ helpers

def db_path(cli_arg: str | None) -> Path:
    if cli_arg:
        return Path(cli_arg).expanduser()
    env = os.environ.get("CLAUDE_USAGE_DB")
    if env:
        return Path(env).expanduser()
    local = Path(__file__).resolve().parent / "usage.db"
    # an installed copy is wiped on upgrade/reinstall, and indexed history must survive that
    installed = bool({"site-packages", "dist-packages"} & set(local.parts))
    if local.exists() or (not installed and os.access(local.parent, os.W_OK)):
        return local
    return Path.home() / ".claude-usage" / "usage.db"


def refresh_for_report(path: Path) -> None:
    """Index what is new before a report. Problems go to stderr; the report still runs."""
    try:
        from indexer import reindex
        extras = False
        if path.exists():
            conn = sqlite3.connect(str(path))
            try:  # keep tool calls fresh once someone has indexed them
                extras = has_extras(conn)
            finally:
                conn.close()
        errors = reindex(path, extras=extras, verbose=False)["errors"]
        if errors:
            print(f"warning: {errors} file(s) could not be indexed - see `claude-usage refresh`", file=sys.stderr)
    except Exception as e:
        print(f"warning: could not refresh, numbers may be behind ({e})", file=sys.stderr)


def connect(path: Path) -> sqlite3.Connection:
    if not path.exists():
        sys.exit(f"no database at {path} - run `claude-usage refresh` to see why")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def resolve_window(window: str) -> tuple[str, str, str]:
    """(from_iso, to_iso, label) in UTC, mirroring the dashboard."""
    now = datetime.now(timezone.utc)
    window = (window or "all").lower()
    if window == "today":
        return (*today_bounds(), "today")  # same configured time zone as the page
    days = WINDOWS.get(window)
    if days is None:
        return "1970-01-01T00:00:00+00:00", (now + timedelta(days=1)).isoformat(), "all"
    return (now - timedelta(days=days)).isoformat(), (now + timedelta(days=1)).isoformat(), window


def filters(args) -> tuple[str, list]:
    """WHERE fragment + params for window/account/project."""
    frm, to, _ = resolve_window(args.window)
    frag, params = "ts >= ? AND ts < ?", [frm, to]
    if getattr(args, "account", None):
        frag += " AND account = ?"
        params.append(args.account)
    if getattr(args, "project", None):
        frag += " AND project = ?"
        params.append(args.project)
    return frag, params


def fmt_money(v) -> str:
    return f"${v:,.2f}" if v is not None else "-"


def fmt_compact(n) -> str:
    n = n or 0
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suffix}"
    return str(int(n))


def table(headers: list[str], rows: list[list[str]], right: set[int] = frozenset()) -> None:
    if not rows:
        print("  (nothing in this window)")
        return
    widths = [max(len(str(h)), *(len(str(r[i])) for r in rows)) for i, h in enumerate(headers)]
    def line(cells):
        out = []
        for i, c in enumerate(cells):
            c = str(c)
            out.append(c.rjust(widths[i]) if i in right else c.ljust(widths[i]))
        return "  " + "  ".join(out)
    print(line(headers))
    print("  " + "  ".join("-" * w for w in widths))
    for r in rows:
        print(line(r))


def scope_line(args) -> str:
    bits = [f"window: {args.window}"]
    if getattr(args, "account", None):
        bits.append(f"account: {args.account}")
    if getattr(args, "project", None):
        bits.append(f"project: {args.project}")
    return " | ".join(bits)


def has_extras(conn) -> bool:
    r = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='tool_calls'"
    ).fetchone()
    return r is not None


def query(conn, sql: str, params=()) -> tuple[list[str], list[dict]]:
    """(column names, rows as dicts): the SQL aliases are the --json keys and --csv header."""
    cur = conn.execute(sql, params)
    return [d[0] for d in cur.description], [dict(r) for r in cur.fetchall()]


def emit(args, fields: list[str], data: list[dict] | dict, show) -> None:
    """Output of every report: --json, --csv (header row first) or the terminal view `show`."""
    if args.json:
        print(json.dumps(data, indent=2))  # ASCII, so safe on any console
    elif args.csv:
        w = csv.DictWriter(sys.stdout, fields, lineterminator="\n")  # the text stream adds \r on Windows
        w.writeheader()
        w.writerows(data if isinstance(data, list) else [data])
    else:
        show()


def show_table(args, title: str, headers: list[str], rows: list[list[str]], right: set[int] = frozenset()) -> None:
    print(f"\n  {title}  ({scope_line(args)})\n")
    table(headers, rows, right)
    print()


# ------------------------------------------------------------------ commands

def cmd_summary(conn, args) -> int:
    frag, p = filters(args)
    _, (r,) = query(conn, f"""
        SELECT ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd,
               COALESCE(SUM({TOKEN_SUM}),0) AS tokens,
               COALESCE(SUM(input_tokens),0) AS input_tokens,
               COALESCE(SUM(output_tokens),0) AS output_tokens,
               COUNT(*) AS messages, COUNT(DISTINCT session_id) AS sessions,
               COUNT(DISTINCT project) AS projects
        FROM messages WHERE {frag}""", p)
    r.update(tool_calls=None, tool_errors=None)  # null until tool calls are indexed
    if has_extras(conn):
        r["tool_calls"], r["tool_errors"] = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(is_error),0) FROM tool_calls WHERE {frag}", p).fetchone()

    def show():
        print(f"\n  Claude usage  ({scope_line(args)})\n")
        print(f"  Would have cost   {fmt_money(r['cost_usd'])}  at standard API rates")
        print(f"  Total tokens      {fmt_compact(r['tokens'])}   "
              f"(in {fmt_compact(r['input_tokens'])} / out {fmt_compact(r['output_tokens'])})")
        print(f"  Messages          {r['messages']:,}")
        print(f"  Sessions          {r['sessions']:,}  across {r['projects']:,} projects")
        if r["tool_calls"] is not None:
            print(f"  Tool calls        {r['tool_calls']:,}  ({r['tool_errors']:,} errors)")
        print()

    emit(args, list(r), r, show)
    return 0


def cmd_projects(conn, args) -> int:
    frag, p = filters(args)
    fields, rows = query(conn, f"""
        SELECT project, COUNT(*) AS messages, COUNT(DISTINCT session_id) AS sessions,
               COALESCE(SUM({TOKEN_SUM}),0) AS tokens, ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd
        FROM messages WHERE {frag}
        GROUP BY project ORDER BY tokens DESC LIMIT ?""", (*p, args.limit))
    emit(args, fields, rows, lambda: show_table(
        args, "Top projects", ["project", "msgs", "sessions", "tokens", "cost"],
        [[r["project"] or "-", f"{r['messages']:,}", f"{r['sessions']:,}",
          fmt_compact(r["tokens"]), fmt_money(r["cost_usd"])] for r in rows], right={1, 2, 3, 4}))
    return 0


def cmd_models(conn, args) -> int:
    frag, p = filters(args)
    fields, rows = query(conn, f"""
        SELECT model, COUNT(*) AS messages,
               COALESCE(SUM({TOKEN_SUM}),0) AS tokens, ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd
        FROM messages WHERE {frag}
        GROUP BY model ORDER BY tokens DESC""", p)
    emit(args, fields, rows, lambda: show_table(
        args, "By model", ["model", "msgs", "tokens", "cost"],
        [[r["model"], f"{r['messages']:,}", fmt_compact(r["tokens"]), fmt_money(r["cost_usd"])]
         for r in rows], right={1, 2, 3}))
    return 0


def cmd_accounts(conn, args) -> int:
    frag, p = filters(args)
    fields, rows = query(conn, f"""
        SELECT account, COUNT(*) AS messages, COUNT(DISTINCT project) AS projects,
               COALESCE(SUM({TOKEN_SUM}),0) AS tokens, ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd
        FROM messages WHERE {frag}
        GROUP BY account ORDER BY tokens DESC""", p)
    emit(args, fields, rows, lambda: show_table(
        args, "By account", ["account", "msgs", "projects", "tokens", "would-have-cost"],
        [[r["account"], f"{r['messages']:,}", f"{r['projects']:,}",
          fmt_compact(r["tokens"]), fmt_money(r["cost_usd"])] for r in rows], right={1, 2, 3, 4}))
    return 0


def cmd_tools(conn, args) -> int:
    if not has_extras(conn):
        sys.exit("tool calls are not indexed - run `claude-usage refresh --all` first")
    frag, p = filters(args)
    fields, rows = query(conn, f"""
        SELECT tool_name AS tool, COUNT(*) AS uses, COALESCE(SUM(is_error),0) AS errors
        FROM tool_calls WHERE {frag}
        GROUP BY tool_name ORDER BY uses DESC LIMIT ?""", (*p, args.limit))
    emit(args, fields, rows, lambda: show_table(
        args, "Tool usage", ["tool", "uses", "errors"],
        [[r["tool"], f"{r['uses']:,}", f"{r['errors']:,}"] for r in rows], right={1, 2}))
    return 0


def cmd_calls(conn, args) -> int:
    if not has_extras(conn):
        sys.exit("tool calls are not indexed - run `claude-usage refresh --all` first")
    frag, p = filters(args)
    if args.tool:
        frag += " AND tool_name = ?"
        p.append(args.tool)
    if args.errors:
        frag += " AND is_error = 1"
    _, found = query(conn, f"""
        SELECT ts, tool_name, project, target_path, command_verb, skill,
               subagent_type, mcp_server, is_error
        FROM tool_calls WHERE {frag}
        ORDER BY ts DESC LIMIT ?""", (*p, args.limit))

    def detail(r):
        return (r["command_verb"] if r["tool_name"] == "Bash" and r["command_verb"] else None) \
            or (("/" + r["skill"]) if r["skill"] else None) \
            or r["subagent_type"] or r["target_path"] or r["mcp_server"] or ""

    def short(d):
        return d if len(d) <= 60 else "..." + d[-57:]

    rows = [{"ts": r["ts"], "tool": r["tool_name"], "detail": detail(r), "project": r["project"],
             "is_error": r["is_error"]} for r in found]
    emit(args, ["ts", "tool", "detail", "project", "is_error"], rows, lambda: show_table(
        args, "Latest tool calls", ["time", "tool", "detail", "project", ""],
        [[r["ts"][:19].replace("T", " "), r["tool"], short(r["detail"]),
          r["project"] or "-", "ERR" if r["is_error"] else ""] for r in rows]))
    return 0


# ------------------------------------------------------------------ status line
# https://code.claude.com/docs/en/statusline: Claude Code sends JSON on stdin and shows what we print.

def _number(v) -> float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _stdin_json() -> dict:
    try:
        if sys.stdin.isatty():  # run by hand: nothing is coming
            return {}
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _today_cost(path: Path, update: bool) -> float | None:
    """Today's cost from the index, or None without a complete index to add the new data to."""
    try:
        import indexer
        if not path.exists():
            return None
        conn = sqlite3.connect(str(path))
        try:
            meta = dict(conn.execute("SELECT k, v FROM meta"))
        finally:
            conn.close()
        # a first pass or a schema re-read takes too long here: any report does it
        if "last_index_at" not in meta or meta.get("backfill_version") != indexer.SCHEMA_VERSION:
            return None
        try:  # cached prices only: no network, and no waiting for another refresh
            if update:
                indexer.reindex(path, verbose=False, wait=0, quick=True)
        except sqlite3.OperationalError as e:
            if "locked" not in str(e):
                raise
        conn = sqlite3.connect(str(path))
        try:
            return conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM messages WHERE ts >= ? AND ts < ?",
                                today_bounds()).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return None


def _limit(label: str, window) -> str | None:
    pct = _number(window.get("used_percentage")) if isinstance(window, dict) else None
    if pct is None:
        return None
    text = f"{label} {pct:.0f}%"
    at = _number(window.get("resets_at"))
    if at is not None:
        try:
            when = datetime.fromtimestamp(at, get_tz())
            day = "" if when.date() == datetime.now(when.tzinfo).date() else f"{when:%a} "
            text += f" (resets {day}{when:%H:%M})"
        except (OverflowError, ValueError, OSError):
            pass
    return text


def cmd_statusline(args) -> int:
    """One line, each part only if its data is there. Never fails: Claude Code would show nothing."""
    data = _stdin_json()
    cost, limits = (v if isinstance(v, dict) else {} for v in (data.get("cost"), data.get("rate_limits")))
    today = _today_cost(db_path(args.db), update=not args.db)
    session = _number(cost.get("total_cost_usd"))
    parts = [f"today {fmt_money(today)}" if today is not None else None,
             f"session {fmt_money(session)}" if session is not None else None,
             _limit("5h", limits.get("five_hour")),
             _limit("week", limits.get("seven_day"))]
    print(" | ".join(p for p in parts if p))
    return 0


def cmd_refresh(args) -> int:
    from indexer import reindex
    path = db_path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = reindex(path, force=args.force, extras=args.all)
    print(f"db: {path}")
    return 0 if summary else 1


def cmd_dash(args) -> int:
    import dashboard
    if args.all and "--all" not in sys.argv:
        sys.argv.append("--all")
    if args.no_watch and "--no-watch" not in sys.argv:
        sys.argv.append("--no-watch")
    dashboard.main()
    return 0


# ------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="claude-usage",
        description="Claude Code usage stats in the terminal (same data as the dashboard).",
    )
    ap.add_argument("--db", help="path to usage.db (default: auto-resolve)")
    sub = ap.add_subparsers(dest="cmd")

    def common(sp, limit=None):
        sp.add_argument("-w", "--window", default="all",
                        help="all|1y|6m|3m|1m|15d|1w|today (default: all)")
        sp.add_argument("-a", "--account", default="", help="filter to one account")
        sp.add_argument("-p", "--project", default="", help="filter to one project")
        if limit:
            sp.add_argument("-n", "--limit", type=int, default=limit)
        out = sp.add_mutually_exclusive_group()
        out.add_argument("--json", action="store_true", help="JSON on stdout")
        out.add_argument("--csv", action="store_true", help="CSV on stdout, header row first")

    common(sub.add_parser("summary", help="headline numbers (default command)"))
    common(sub.add_parser("projects", help="top projects"), limit=15)
    common(sub.add_parser("models", help="tokens + cost per model"))
    common(sub.add_parser("accounts", help="per-account rollup"))
    common(sub.add_parser("tools", help="tool usage counts"), limit=20)
    calls = sub.add_parser("calls", help="latest individual tool calls")
    common(calls, limit=25)
    calls.add_argument("-t", "--tool", default="", help="filter to one tool name")
    calls.add_argument("--errors", action="store_true", help="errored calls only")

    sub.add_parser("statusline", help="one line for Claude Code's status line (reads its JSON on stdin)")

    ref = sub.add_parser("refresh", help="re-index ~/.claude*/projects logs")
    ref.add_argument("--all", action="store_true", help="also index tool calls + slash prompts")
    ref.add_argument("--force", action="store_true", help="re-parse every file")

    dash = sub.add_parser("dash", help="launch the web dashboard")
    dash.add_argument("--all", action="store_true", help="enable the Activity & tools tab")
    dash.add_argument("--no-watch", action="store_true",
                      help="do not auto-reindex when new activity appears")

    # a redirected Windows console is cp1252: print "?" rather than crash on a project name
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = ap.parse_args(argv)
    cmd = args.cmd or "summary"
    if cmd == "refresh":
        return cmd_refresh(args)
    if cmd == "dash":
        return cmd_dash(args)
    if cmd == "statusline":
        return cmd_statusline(args)
    if args.cmd is None:  # bare `claude-usage` -> summary with defaults
        args.window, args.account, args.project = "all", "", ""
        args.json = args.csv = False
    if args.csv and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # a file of data, not console text

    path = db_path(args.db)
    if not args.db:  # a database named by hand may be a backup: read it as it is
        refresh_for_report(path)
    conn = connect(path)
    try:
        return {"summary": cmd_summary, "projects": cmd_projects, "models": cmd_models,
                "accounts": cmd_accounts, "tools": cmd_tools, "calls": cmd_calls}[cmd](conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
