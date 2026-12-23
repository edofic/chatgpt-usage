#!/usr/bin/env python3
"""Collect Codex, Claude, Antigravity, and Grok plan limits and serve a read-only dashboard."""

import antigravity
import claude
import grok
import fcntl
import json
import math
import os
import select
import sqlite3
import subprocess
import sys
import time
import rightsizing
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DATABASE_PATH", ROOT / "data" / "usage.sqlite"))
CODEX_BIN = os.environ.get("CODEX_BIN", "codex").strip()
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "").strip()
AGY_BIN = os.environ.get("AGY_BIN", "").strip()
GROK_BIN = os.environ.get("GROK_BIN", "").strip()
KINDS = {300: "5h", 10080: "week"}
RESET_TOLERANCE = 60  # Reported reset timestamps can vary by a few seconds.
PROVIDERS = ("codex", "claude", "antigravity", "grok")


class CollectionError(Exception):
    pass


def configured_binaries():
    """Map each provider to its CLI; an empty value turns that provider off."""
    return {"codex": CODEX_BIN, "claude": CLAUDE_BIN,
            "antigravity": AGY_BIN, "grok": GROK_BIN}


def database():
    DB_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=10000")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS samples (
            id INTEGER PRIMARY KEY,
            sampled_at INTEGER NOT NULL,
            account_id TEXT NOT NULL,
            source_key TEXT NOT NULL,
            limit_id TEXT NOT NULL,
            limit_name TEXT,
            limit_description TEXT,
            window_kind TEXT NOT NULL,
            duration_mins INTEGER NOT NULL,
            resets_at INTEGER NOT NULL,
            used_percent REAL NOT NULL,
            provider TEXT NOT NULL DEFAULT 'codex',
            UNIQUE (sampled_at, account_id, source_key)
        );
        CREATE INDEX IF NOT EXISTS samples_account_source_cycle
          ON samples (account_id, source_key, resets_at, sampled_at);
        CREATE TABLE IF NOT EXISTS collection_runs (
            id INTEGER PRIMARY KEY,
            checked_at INTEGER NOT NULL,
            ok INTEGER NOT NULL,
            status TEXT NOT NULL,
            sample_count INTEGER NOT NULL DEFAULT 0,
            provider TEXT NOT NULL DEFAULT 'codex'
        );
    """)
    sample_columns = {row["name"] for row in connection.execute("PRAGMA table_info(samples)")}
    if "provider" not in sample_columns:
        connection.execute("ALTER TABLE samples ADD COLUMN provider TEXT NOT NULL DEFAULT 'codex'")
    if "limit_description" not in sample_columns:
        connection.execute("ALTER TABLE samples ADD COLUMN limit_description TEXT")
    run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(collection_runs)")}
    if "provider" not in run_columns:
        connection.execute("ALTER TABLE collection_runs ADD COLUMN provider TEXT NOT NULL DEFAULT 'codex'")
    connection.executescript("""
        CREATE INDEX IF NOT EXISTS samples_provider_account_source_cycle
          ON samples (provider, account_id, source_key, resets_at, sampled_at);
        CREATE INDEX IF NOT EXISTS collection_runs_provider_id
          ON collection_runs (provider, id);
    """)
    _migrate_antigravity_account(connection)
    return connection


def _migrate_antigravity_account(connection):
    """Merge a single legacy ag:<sub> Antigravity account into ag:default."""
    default_id = antigravity.DEFAULT_ACCOUNT_ID
    legacy_accounts = [
        row["account_id"]
        for row in connection.execute(
            """SELECT DISTINCT account_id FROM samples
               WHERE provider = 'antigravity' AND account_id != ?
               LIMIT 2""",
            (default_id,),
        )
    ]
    if len(legacy_accounts) != 1:
        return
    legacy_id = legacy_accounts[0]
    collision = connection.execute(
        """SELECT 1 FROM samples a
           JOIN samples b
             ON a.sampled_at = b.sampled_at AND a.source_key = b.source_key
           WHERE a.account_id = ? AND b.provider = 'antigravity' AND b.account_id = ?
           LIMIT 1""",
        (default_id, legacy_id),
    ).fetchone()
    if collision:
        return
    with connection:
        connection.execute(
            """UPDATE samples SET account_id = ?
               WHERE provider = 'antigravity' AND account_id = ?""",
            (default_id, legacy_id),
        )


def read_limits():
    """Use the documented app-server RPC and never persist or print its raw reply."""
    try:
        process = subprocess.Popen(
            [CODEX_BIN, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError as exc:
        raise CollectionError("codex_unavailable") from exc
    try:
        deadline = time.monotonic() + 25
        buffer = b""

        def send(request):
            try:
                process.stdin.write((json.dumps(request) + "\n").encode())
                process.stdin.flush()
            except BrokenPipeError as exc:
                raise CollectionError("codex_exited") from exc

        def response(request_id, error_status):
            nonlocal buffer
            while time.monotonic() < deadline:
                # Drain complete buffered messages before waiting on the pipe.
                # A notification and reply can arrive in a single read.
                if b"\n" not in buffer:
                    ready, _, _ = select.select(
                        [process.stdout], [], [], min(1, max(0, deadline - time.monotonic())))
                    if not ready:
                        if process.poll() is not None:
                            raise CollectionError("codex_exited")
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise CollectionError("codex_exited")
                    buffer += chunk
                    continue
                line, buffer = buffer.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise CollectionError("invalid_response") from exc
                if not isinstance(message, dict):
                    raise CollectionError("invalid_response")
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise CollectionError(error_status)
                result = message.get("result")
                if not isinstance(result, dict):
                    raise CollectionError("invalid_response")
                return result
            raise CollectionError("timeout")

        send({"method": "initialize", "id": 1, "params": {"clientInfo": {
            "name": "chatgpt_usage", "title": "ChatGPT Usage", "version": "0.1.0"}}})
        response(1, "initialization_failed")
        send({"method": "initialized", "params": {}})
        send({"method": "account/rateLimits/read", "id": 2})
        return response(2, "rate_limits_unavailable")
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdin.close()
        process.stdout.close()


def read_claude_limits():
    if not CLAUDE_BIN:
        raise CollectionError("claude_unconfigured")
    return claude.read_limits(CLAUDE_BIN)


def read_antigravity_limits():
    if not AGY_BIN:
        raise CollectionError("antigravity_unconfigured")
    return antigravity.read_limits(AGY_BIN)


def read_grok_limits():
    if not GROK_BIN:
        raise CollectionError("grok_unconfigured")
    return grok.read_limits(GROK_BIN)


def parsed_samples(result, sampled_at):
    account_id = result.get("accountId")
    if not isinstance(account_id, str) or not account_id:
        raise CollectionError("missing_account")
    buckets = result.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        single = result.get("rateLimits")
        buckets = {single.get("limitId", "codex"): single} if isinstance(single, dict) else {}
    rows = []
    for bucket_id, bucket in buckets.items():
        if not isinstance(bucket_id, str) or not isinstance(bucket, dict):
            continue
        limit_id = bucket.get("limitId") or bucket_id
        if not isinstance(limit_id, str):
            continue
        limit_name = bucket.get("limitName")
        if not isinstance(limit_name, str):
            limit_name = None
        for slot in ("primary", "secondary"):
            window = bucket.get(slot)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            duration = window.get("windowDurationMins")
            reset = window.get("resetsAt")
            if (isinstance(used, bool) or not isinstance(used, (int, float))
                    or not math.isfinite(used) or not 0 <= used <= 100
                    or isinstance(duration, bool) or not isinstance(duration, int)
                    or duration <= 0 or isinstance(reset, bool)
                    or not isinstance(reset, int) or reset <= 0):
                continue
            rows.append((sampled_at, account_id, f"{limit_id}:{slot}", limit_id,
                         limit_name, None, KINDS.get(duration, "other"), duration,
                         reset, float(used), "codex"))
    if not rows:
        raise CollectionError("no_windows")
    return rows


FETCHERS = {
    "codex": lambda at: parsed_samples(read_limits(), at),
    "claude": lambda at: claude.parsed_samples(read_claude_limits(), at),
    "antigravity": lambda at: antigravity.parsed_samples(read_antigravity_limits(), at),
    "grok": lambda at: grok.parsed_samples(read_grok_limits(), at),
}


def collect(min_age=0):
    """Serialize cron and browser refreshes, and reuse a recent result."""
    DB_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (DB_PATH.parent / "collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return collect_locked(min_age)


def _provider_due(connection, provider, now, min_age):
    if not min_age:
        return True
    latest = connection.execute("""SELECT checked_at FROM collection_runs
        WHERE provider = ? ORDER BY id DESC LIMIT 1""", (provider,)).fetchone()
    return not latest or now - latest["checked_at"] >= min_age


def _fetch_provider(provider, now):
    """Return (rows, status); one provider's failure must never affect another."""
    try:
        return FETCHERS[provider](now), "ok"
    except (CollectionError, antigravity.AntigravityError, claude.ClaudeError,
            grok.GrokError) as exc:
        return [], str(exc)
    except Exception as exc:
        # Only the type is logged: the message could quote a provider's reply.
        print(f"{provider} collector raised {type(exc).__name__}", file=sys.stderr)
        return [], f"{provider}_internal_error"


def _store_result(connection, provider, now, rows, status):
    ok = status == "ok"
    with connection:
        connection.executemany("""INSERT OR REPLACE INTO samples
            (sampled_at, account_id, source_key, limit_id, limit_name,
             limit_description, window_kind, duration_mins, resets_at,
             used_percent, provider)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows)
        connection.execute("""INSERT INTO collection_runs
            (checked_at, ok, status, sample_count, provider) VALUES (?, ?, ?, ?, ?)""",
                           (now, int(ok), status, len(rows), provider))
    if ok:
        print(f"stored {len(rows)} {provider} usage window(s)")
    else:
        print(f"{provider} usage collection failed: {status}", file=sys.stderr)


def collect_locked(min_age):
    """Collect every configured provider.

    A missing CLI is recorded but only fails the run when nothing else worked.
    """
    now = int(time.time())
    connection = database()
    try:
        due = [provider for provider, binary in configured_binaries().items()
               if binary and _provider_due(connection, provider, now, min_age)]
        if not due:
            return 0
        # Fetch in parallel so one slow CLI cannot use up the others' time.
        with ThreadPoolExecutor(max_workers=len(due)) as pool:
            results = list(pool.map(lambda provider: _fetch_provider(provider, now), due))
        for provider, (rows, status) in zip(due, results):
            _store_result(connection, provider, now, rows, status)
        statuses = {provider: status for provider, (_, status) in zip(due, results)}
        if "ok" not in statuses.values():
            return 1
        return int(any(status not in ("ok", f"{provider}_unavailable")
                       for provider, status in statuses.items()))
    finally:
        connection.close()


def row_dict(row):
    return dict(row) if row is not None else None


def usage_cycles(connection, account_id, source_key):
    """Group reset estimates into observed cycles without altering raw samples."""
    cycles = []
    awaiting_activity = False
    rows = connection.execute("""SELECT sampled_at, used_percent, resets_at, duration_mins
        FROM samples WHERE account_id = ? AND source_key = ?
        ORDER BY sampled_at, id""", (account_id, source_key))
    for row in rows:
        if row["resets_at"] == 0:
            same_cycle = (bool(cycles)
                          and cycles[-1]["duration_mins"] == row["duration_mins"]
                          and cycles[-1]["resets_at"] == 0)
            if not same_cycle:
                cycles.append({"resets_at": 0,
                               "duration_mins": row["duration_mins"],
                               "reset_estimates": {0},
                               "idle": True,
                               "samples": []})
                awaiting_activity = True
            cycle = cycles[-1]
            cycle["samples"].append({"sampled_at": row["sampled_at"],
                                     "used_percent": row["used_percent"]})
            continue
        start = row["resets_at"] - row["duration_mins"] * 60
        # An unused allowance can report a full window from the check time until
        # activity anchors its reset. Those moving estimates are one idle cycle.
        floating = (row["used_percent"] == 0
                    and abs(start - row["sampled_at"]) <= RESET_TOLERANCE)
        same_cycle = False
        if (cycles and cycles[-1]["duration_mins"] == row["duration_mins"]
                and cycles[-1]["resets_at"] > 0):
            cycle = cycles[-1]
            same_cycle = abs(row["resets_at"] - cycle["resets_at"]) <= RESET_TOLERANCE
            if not same_cycle and awaiting_activity:
                same_cycle = (row["sampled_at"] < cycle["resets_at"]
                              and cycle["samples"][0]["sampled_at"] - RESET_TOLERANCE
                              <= start <= row["sampled_at"] + RESET_TOLERANCE)
        if not same_cycle:
            cycles.append({"resets_at": row["resets_at"],
                           "duration_mins": row["duration_mins"],
                           "reset_estimates": set(),
                           "idle": floating,
                           "samples": []})
            awaiting_activity = floating
        else:
            awaiting_activity = awaiting_activity and floating
        cycle = cycles[-1]
        cycle["resets_at"] = row["resets_at"]
        cycle["idle"] = awaiting_activity
        cycle["reset_estimates"].add(row["resets_at"])
        cycle["samples"].append({"sampled_at": row["sampled_at"],
                                 "used_percent": row["used_percent"]})
    return cycles


def series(connection, account_id, source_key, reset):
    for cycle in reversed(usage_cycles(connection, account_id, source_key)):
        if reset in cycle["reset_estimates"]:
            return cycle["samples"]
    return []


def dashboard():
    connection = database()
    try:
        provider_runs = {}
        for provider in PROVIDERS:
            provider_runs[provider] = row_dict(connection.execute("""SELECT checked_at, ok, status, sample_count
                FROM collection_runs WHERE provider = ? ORDER BY id DESC LIMIT 1""", (provider,)).fetchone())
        run = next((provider_runs[p] for p in PROVIDERS if provider_runs[p]), None)
        windows = []
        for provider in PROVIDERS:
            account = connection.execute("""SELECT account_id FROM samples
                WHERE provider = ? ORDER BY sampled_at DESC, id DESC LIMIT 1""", (provider,)).fetchone()
            if not account:
                continue
            rows = connection.execute("""SELECT s.* FROM samples s JOIN (
                SELECT source_key, MAX(id) AS latest_id FROM samples
                WHERE provider = ? AND account_id = ? GROUP BY source_key
            ) latest ON latest.latest_id = s.id
            WHERE s.window_kind IN ('5h', 'week')
            ORDER BY CASE s.limit_id
                         WHEN 'codex' THEN 0
                         WHEN 'gemini' THEN 0
                         WHEN '3p' THEN 1
                         WHEN 'gemini-argon' THEN 2
                         ELSE 3
                     END,
                     s.limit_id,
                     CASE s.window_kind WHEN '5h' THEN 0 ELSE 1 END""",
                (provider, account["account_id"])).fetchall()
            for row in rows:
                item = dict(row)
                item.pop("account_id")
                item.pop("id")
                cycles = usage_cycles(connection, account["account_id"], row["source_key"])
                cycles = [cycle for cycle in cycles
                          if cycle["duration_mins"] == row["duration_mins"]]
                anchored = [cycle for cycle in cycles if cycle["resets_at"] > 0]
                current = cycles[-1]
                item["idle"] = bool(current["idle"])
                item["cycles"] = [cycle["resets_at"] for cycle in reversed(anchored[-16:])]
                item["samples"] = [] if current["resets_at"] == 0 else current["samples"]
                windows.append(item)
        return {
            "last_run": run,
            "providers": {
                provider: {"configured": bool(binary), "last_run": provider_runs[provider]}
                for provider, binary in configured_binaries().items()
            },
            "server_time": int(time.time()),
            "windows": windows,
        }
    finally:
        connection.close()


def history(source_key, reset, provider=None):
    connection = database()
    try:
        if provider in PROVIDERS:
            account = connection.execute("""SELECT account_id FROM samples
                WHERE provider = ? AND source_key = ?
                ORDER BY sampled_at DESC, id DESC LIMIT 1""", (provider, source_key)).fetchone()
        else:
            account = connection.execute("""SELECT account_id FROM samples
                WHERE source_key = ?
                ORDER BY sampled_at DESC, id DESC LIMIT 1""", (source_key,)).fetchone()
        if not account:
            return []
        return series(connection, account["account_id"], source_key, reset)
    finally:
        connection.close()


def rightsizing_report(config=None):
    connection = database()
    try:
        return rightsizing.compare(rightsizing.evidence(connection, usage_cycles),
                                  {} if config is None else config, int(time.time()))
    finally:
        connection.close()


class Handler(BaseHTTPRequestHandler):
    def send_json(self, value, status=200):
        payload = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path)
        if path.path == "/health":
            self.send_json({"ok": True})
        elif path.path == "/api/dashboard":
            self.send_json(dashboard())
        elif path.path == "/api/rightsizing":
            self.send_json(rightsizing_report())
        elif path.path == "/api/series":
            query = parse_qs(path.query)
            source = query.get("source", [""])[0]
            reset = query.get("reset", [""])[0]
            provider = query.get("provider", [""])[0] or None
            if (len(source) > 200 or not source or not reset.isdecimal()
                    or (provider is not None and provider not in PROVIDERS)):
                self.send_json({"error": "invalid request"}, 400)
            else:
                self.send_json({"samples": history(source, int(reset), provider=provider)})
        elif path.path in ("/", "/index.html", "/icon.svg", "/rightsizing.js", "/rightsizing.css"):
            filename = "index.html" if path.path == "/" else path.path[1:]
            payload = (ROOT / "static" / filename).read_bytes()
            self.send_response(200)
            types = {".svg": "image/svg+xml", ".js": "text/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8"}
            self.send_header("Content-Type", types[Path(filename).suffix])
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_error(404)

    def do_POST(self):
        request = urlparse(self.path)
        if request.path == "/api/rightsizing":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    raise ValueError("Comparison request must be between 1 and 65536 bytes.")
                config = json.loads(self.rfile.read(length))
                report = rightsizing_report(config)
            except (ValueError, UnicodeDecodeError) as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            self.send_json(report)
            return
        if request.path != "/api/refresh":
            self.send_error(404)
            return
        force = parse_qs(request.query).get("force") == ["1"]
        collect(min_age=0 if force else 60)
        self.send_json(dashboard())


def serve():
    connection = database()
    connection.close()
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"serving on 127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("serve", "collect"):
        print("usage: app.py {serve|collect}", file=sys.stderr)
        sys.exit(2)
    sys.exit(collect() if sys.argv[1] == "collect" else serve())
