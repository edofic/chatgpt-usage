import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class ReadLimitsTest(unittest.TestCase):
    def run_server(self, body):
        # Use a real pipe to exercise message framing and initialization order.
        popen = subprocess.Popen
        script = "import json, select, sys, time\n" + body

        def start(*args, **kwargs):
            return popen([sys.executable, "-u", "-c", script], **kwargs)

        with patch.object(app.subprocess, "Popen", side_effect=start):
            return app.read_limits()

    def test_initialization_finishes_before_read_and_batched_reply_is_drained(self):
        result = self.run_server('''
request = json.loads(sys.stdin.buffer.readline())
assert request['method'] == 'initialize'
assert not select.select([sys.stdin.buffer], [], [], 0.05)[0]
print(json.dumps({'id': request['id'], 'result': {}}), flush=True)
assert json.loads(sys.stdin.buffer.readline())['method'] == 'initialized'
request = json.loads(sys.stdin.buffer.readline())
assert request['method'] == 'account/rateLimits/read'
sys.stdout.write(json.dumps({'method': 'account/updated', 'params': {}}) + '\\n'
                 + json.dumps({'id': request['id'], 'result': {'accountId': 'test'}}) + '\\n')
sys.stdout.flush()
time.sleep(5)
''')
        self.assertEqual(result, {"accountId": "test"})

    def test_initialization_error_is_reported_separately(self):
        with self.assertRaisesRegex(app.CollectionError, "^initialization_failed$"):
            self.run_server('''
request = json.loads(sys.stdin.buffer.readline())
print(json.dumps({'id': request['id'], 'error': {'message': 'private details'}}), flush=True)
time.sleep(5)
''')

    def test_upstream_error_does_not_expose_raw_details(self):
        with self.assertRaisesRegex(app.CollectionError, "^rate_limits_unavailable$"):
            self.run_server('''
request = json.loads(sys.stdin.buffer.readline())
print(json.dumps({'id': request['id'], 'result': {}}), flush=True)
sys.stdin.buffer.readline()
request = json.loads(sys.stdin.buffer.readline())
print(json.dumps({'id': request['id'], 'error': {'message': 'private details'}}), flush=True)
time.sleep(5)
''')


class UsageCyclesTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_path = patch.object(app, "DB_PATH", Path(self.directory.name) / "usage.sqlite")
        self.database_path.start()
        self.addCleanup(self.database_path.stop)
        self.connection = app.database()
        self.addCleanup(self.connection.close)
        self.start = 1_800_000_000
        self.week = 10080 * 60

    def sample(self, at, reset, used, account="account", source="codex:primary", duration=10080):
        self.connection.execute("""INSERT INTO samples
            (sampled_at, account_id, source_key, limit_id, window_kind,
             duration_mins, resets_at, used_percent) VALUES (?, ?, ?, 'codex', ?, ?, ?, ?)""",
            (at, account, source, app.KINDS.get(duration, "other"), duration, reset, used))
        self.connection.commit()

    def cycles(self):
        return app.usage_cycles(self.connection, "account", "codex:primary")

    def test_overnight_idle_estimates_and_jitter_are_one_new_cycle(self):
        previous_reset = self.start + 4 * 86400
        self.sample(self.start - 600, previous_reset, 86)
        idle_resets = []
        for at in range(self.start, self.start + 8 * 3600 + 1, 600):
            idle_resets.append(at + self.week + 1)
            self.sample(at, idle_resets[-1], 0)
        anchored_reset = self.start + 8 * 3600 + self.week + 40
        self.sample(self.start + 8 * 3600 + 600, anchored_reset, 0)
        self.sample(self.start + 9 * 3600, anchored_reset + 1, 2)
        self.sample(self.start + 10 * 3600, anchored_reset, 17)

        cycles = self.cycles()
        self.assertEqual([c["resets_at"] for c in cycles], [previous_reset, anchored_reset])
        self.assertEqual(len(cycles[-1]["samples"]), 52)
        # A URL containing an earlier estimate still returns the entire window.
        self.assertEqual(app.series(self.connection, "account", "codex:primary", idle_resets[0]),
                         cycles[-1]["samples"])
        dashboard = app.dashboard()["windows"][0]
        self.assertEqual(dashboard["cycles"], [anchored_reset, previous_reset])
        self.assertEqual(dashboard["samples"], cycles[-1]["samples"])
        self.assertEqual(app.history("codex:primary", previous_reset), cycles[0]["samples"])
        # Read-time grouping preserves every original reset estimate.
        count = self.connection.execute("SELECT COUNT(DISTINCT resets_at) FROM samples").fetchone()[0]
        self.assertEqual(count, 52)

    def test_active_timestamp_variations_keep_all_samples(self):
        reset = self.start + self.week
        for offset, delta in ((0, 0), (600, 1), (1200, 0), (1800, -1)):
            self.sample(self.start + offset, reset + delta, 10)
        self.assertEqual(len(self.cycles()), 1)
        self.assertEqual(len(self.cycles()[0]["samples"]), 4)

    def test_real_reset_after_usage_starts_a_new_cycle(self):
        reset = self.start + self.week
        self.sample(self.start, reset, 80)
        self.sample(reset - 600, reset, 90)
        self.sample(reset + 600, reset + 600 + self.week, 0)
        self.sample(reset + 1200, reset + 600 + self.week, 1)
        self.assertEqual(len(self.cycles()), 2)
        self.assertEqual([len(c["samples"]) for c in self.cycles()], [2, 2])

    def test_fixed_unused_window_does_not_merge_a_different_reset(self):
        reset = self.start + self.week
        self.sample(self.start + 3600, reset, 0)
        self.sample(self.start + 7200, reset + 3600, 0)
        self.assertEqual(len(self.cycles()), 2)

    def test_gap_beyond_an_idle_deadline_starts_a_new_cycle(self):
        reset = self.start + self.week
        self.sample(self.start, reset, 0)
        self.sample(reset + 600, reset + 600 + self.week, 0)
        self.assertEqual(len(self.cycles()), 2)

    def test_pending_cycle_can_anchor_on_first_nonzero_sample(self):
        self.sample(self.start, self.start + self.week, 0)
        self.sample(self.start + 3600, self.start + 3600 + self.week, 0)
        self.sample(self.start + 7200, self.start + 7000 + self.week, 2)
        self.assertEqual(len(self.cycles()), 1)

    def test_accounts_sources_and_durations_stay_separate(self):
        reset = self.start + self.week
        self.sample(self.start, reset, 0)
        self.sample(self.start + 600, reset, 10, account="other-account")
        self.sample(self.start + 600, reset, 20, source="other:primary")
        self.sample(self.start + 1200, self.start + 18000, 0, duration=300)
        self.assertEqual([len(c["samples"]) for c in self.cycles()], [1, 1])
        self.assertEqual(app.series(self.connection, "account", "codex:primary", 123), [])

    def test_plan_change_moves_weekly_window_and_exposes_five_hour_window(self):
        self.sample(self.start, self.start + self.week, 1)
        result = {"accountId": "account", "rateLimitsByLimitId": {"codex": {
            "planType": "plus",
            "primary": {"windowDurationMins": 300, "usedPercent": 2,
                        "resetsAt": self.start + 18000},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 11,
                          "resetsAt": self.start + self.week},
        }}}
        with patch.object(app, "read_limits", return_value=result), \
                patch.object(app.time, "time", return_value=self.start + 600):
            self.assertEqual(app.collect(), 0)
        dashboard = app.dashboard()
        self.assertEqual(dashboard["last_run"]["sample_count"], 2)
        five, week = dashboard["windows"]
        self.assertEqual((five["window_kind"], five["source_key"], five["used_percent"]),
                         ("5h", "codex:primary", 2))
        self.assertEqual((week["window_kind"], week["source_key"], week["used_percent"]),
                         ("week", "codex:secondary", 11))
        self.assertEqual(len(five["samples"]), 1)
        self.assertEqual(five["samples"][0]["used_percent"], 2)

    def test_failed_collection_preserves_samples_and_next_success_recovers(self):
        self.sample(self.start, self.start + self.week, 1)
        with patch.object(app, "read_limits", side_effect=app.CollectionError("rate_limits_unavailable")):
            self.assertEqual(app.collect(), 1)
        failed = app.dashboard()
        self.assertFalse(failed["last_run"]["ok"])
        self.assertEqual(failed["windows"][0]["used_percent"], 1)
        result = {"accountId": "account", "rateLimits": {"limitId": "codex",
            "primary": {"windowDurationMins": 10080, "usedPercent": 2,
                        "resetsAt": self.start + self.week}}}
        with patch.object(app, "read_limits", return_value=result):
            self.assertEqual(app.collect(), 0)
        recovered = app.dashboard()
        self.assertTrue(recovered["last_run"]["ok"])
        self.assertEqual(recovered["windows"][0]["used_percent"], 2)


class AntigravityTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "usage.sqlite"
        patcher = patch.object(app, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start = 1_800_000_000
        self.week = 10080 * 60
        self.five = 300 * 60

    def sample_summary(self, *, three_p_reset="1970-01-01T00:00:00Z", three_p_remaining=1.0, argon_remaining=1.0,
                       argon_reset="2026-11-28T16:30:34Z"):
        three_p_week = {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                        "remaining_fraction": three_p_remaining}
        three_p_5h = {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                      "remaining_fraction": three_p_remaining}
        if three_p_reset:
            three_p_week["reset_time"] = three_p_reset
            three_p_5h["reset_time"] = three_p_reset
        return {
            "accountId": "ag:default",
            "summary": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen, Gemini 3.8 Flash",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                             "reset_time": "2026-11-28T11:23:22Z", "remaining_fraction": 0.9273819},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                             "reset_time": "2026-11-21T21:23:22Z", "remaining_fraction": 0.96950996},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
                        "buckets": [three_p_week, three_p_5h],
                    },
                    {
                        "name": "Gemini 4 Argon",
                        "description": "For paid Pro plans, Argon quota is separate.",
                        "buckets": [
                            {"id": "gemini-argon-wtu-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                             "reset_time": argon_reset, "remaining_fraction": argon_remaining},
                        ],
                    },
                ]
            },
        }

    def test_antigravity_parsing_handles_all_groups_and_unanchored_resets(self):
        import antigravity
        rows = antigravity.parsed_samples(self.sample_summary(), self.start)
        by_key = {row[2]: row for row in rows}
        self.assertEqual(set(by_key), {
            "antigravity:gemini-weekly", "antigravity:gemini-5h",
            "antigravity:3p-weekly", "antigravity:3p-5h",
            "antigravity:gemini-argon-wtu-weekly",
        })
        self.assertEqual(by_key["antigravity:gemini-weekly"][3], "gemini")
        self.assertEqual(by_key["antigravity:gemini-weekly"][6], "week")
        self.assertAlmostEqual(by_key["antigravity:gemini-weekly"][9], 7.26181, places=4)
        self.assertEqual(by_key["antigravity:3p-5h"][3], "3p")
        self.assertEqual(by_key["antigravity:3p-5h"][8], 0)
        self.assertEqual(by_key["antigravity:gemini-argon-wtu-weekly"][3], "gemini-argon")
        self.assertEqual(by_key["antigravity:gemini-argon-wtu-weekly"][10], "antigravity")

        rows_omitted = antigravity.parsed_samples(self.sample_summary(three_p_reset=None), self.start)
        by_key_omitted = {row[2]: row for row in rows_omitted}
        self.assertEqual(by_key_omitted["antigravity:3p-5h"][8], 0)

        with self.assertRaisesRegex(antigravity.AntigravityError, "^antigravity_no_windows$"):
            antigravity.parsed_samples({"accountId": "ag:default", "summary": {"groups": []}}, self.start)

    def test_unanchored_idle_cycles_transition_to_active_and_back(self):
        connection = app.database()
        self.addCleanup(connection.close)

        def insert(at, reset, used, source="antigravity:3p-5h", limit_id="3p", duration=300):
            connection.execute("""INSERT INTO samples
                (sampled_at, account_id, source_key, limit_id, limit_name, window_kind,
                 duration_mins, resets_at, used_percent, provider)
                VALUES (?, 'ag:1', ?, ?, 'Claude and GPT models', ?, ?, ?, ?, 'antigravity')""",
                (at, source, limit_id, app.KINDS[duration], duration, reset, used))
            connection.commit()

        # Untouched with omitted resetTime -> idle cycle with resets_at=0.
        insert(self.start, 0, 0)
        insert(self.start + 600, 0, 0)
        dash_idle = app.dashboard()
        w = dash_idle["windows"][0]
        self.assertTrue(w["idle"])
        self.assertEqual(w["cycles"], [])
        self.assertEqual(w["samples"], [])

        # First request anchors a 5h window.
        anchored = self.start + 1200 + self.five
        insert(self.start + 1200, anchored, 12.5)
        insert(self.start + 1800, anchored, 25.0)
        dash_active = app.dashboard()
        w = dash_active["windows"][0]
        self.assertFalse(w["idle"])
        self.assertEqual(w["cycles"], [anchored])
        self.assertEqual(len(w["samples"]), 2)

        # Window expires and returns to omitted resetTime; past anchored cycle stays browseable.
        insert(anchored + 600, 0, 0)
        dash_after = app.dashboard()
        w = dash_after["windows"][0]
        self.assertTrue(w["idle"])
        self.assertEqual(w["cycles"], [anchored])
        self.assertEqual(w["samples"], [])
        self.assertEqual(len(app.history("antigravity:3p-5h", anchored, provider="antigravity")), 2)

    def test_floating_argon_reports_idle_until_used(self):
        connection = app.database()
        self.addCleanup(connection.close)
        for offset in (0, 600, 1200):
            at = self.start + offset
            connection.execute("""INSERT INTO samples
                (sampled_at, account_id, source_key, limit_id, limit_name, window_kind,
                 duration_mins, resets_at, used_percent, provider)
                VALUES (?, 'ag:1', 'antigravity:gemini-argon-wtu-weekly', 'gemini-argon',
                        'Gemini 4 Argon', 'week', 10080, ?, 0, 'antigravity')""",
                (at, at + self.week))
        connection.commit()
        dash = app.dashboard()
        self.assertTrue(dash["windows"][0]["idle"])

    def test_multiprovider_collection_isolates_failures(self):
        codex_result = {"accountId": "codex-acct", "rateLimitsByLimitId": {"codex": {
            "primary": {"windowDurationMins": 300, "usedPercent": 14, "resetsAt": self.start + self.five},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 26, "resetsAt": self.start + self.week},
        }}}
        with patch.object(app, "AGY_BIN", "/usr/local/bin/agy"), \
                patch.object(app, "read_limits", side_effect=app.CollectionError("rate_limits_unavailable")), \
                patch.object(app, "read_antigravity_limits", return_value=self.sample_summary()), \
                patch.object(app.time, "time", return_value=self.start):
            self.assertEqual(app.collect(), 1)

        dash = app.dashboard()
        self.assertFalse(dash["providers"]["codex"]["last_run"]["ok"])
        self.assertTrue(dash["providers"]["antigravity"]["last_run"]["ok"])
        self.assertEqual(dash["providers"]["antigravity"]["last_run"]["sample_count"], 5)
        self.assertEqual(len(dash["windows"]), 5)

        # Now Codex recovers while Antigravity fails; both providers' latest samples remain visible.
        import antigravity
        with patch.object(app, "AGY_BIN", "/usr/local/bin/agy"), \
                patch.object(app, "read_limits", return_value=codex_result), \
                patch.object(app, "read_antigravity_limits",
                             side_effect=antigravity.AntigravityError("antigravity_quota_unavailable")), \
                patch.object(app.time, "time", return_value=self.start + 600):
            self.assertEqual(app.collect(), 1)

        dash2 = app.dashboard()
        self.assertTrue(dash2["providers"]["codex"]["last_run"]["ok"])
        self.assertFalse(dash2["providers"]["antigravity"]["last_run"]["ok"])
        providers = {w["provider"] for w in dash2["windows"]}
        self.assertEqual(providers, {"codex", "antigravity"})
        self.assertEqual(len(dash2["windows"]), 7)

    def test_legacy_database_migrates_cleanly(self):
        import sqlite3
        raw = sqlite3.connect(self.db_path)
        raw.executescript("""
            CREATE TABLE samples (
                id INTEGER PRIMARY KEY,
                sampled_at INTEGER NOT NULL,
                account_id TEXT NOT NULL,
                source_key TEXT NOT NULL,
                limit_id TEXT NOT NULL,
                limit_name TEXT,
                window_kind TEXT NOT NULL,
                duration_mins INTEGER NOT NULL,
                resets_at INTEGER NOT NULL,
                used_percent REAL NOT NULL,
                UNIQUE (sampled_at, account_id, source_key)
            );
            CREATE TABLE collection_runs (
                id INTEGER PRIMARY KEY,
                checked_at INTEGER NOT NULL,
                ok INTEGER NOT NULL,
                status TEXT NOT NULL,
                sample_count INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO samples (sampled_at, account_id, source_key, limit_id, window_kind,
                                 duration_mins, resets_at, used_percent)
            VALUES (1800000000, 'legacy-acct', 'codex:secondary', 'codex', 'week', 10080, 1800604800, 15);
            INSERT INTO collection_runs (checked_at, ok, status, sample_count)
            VALUES (1800000000, 1, 'ok', 1);
        """)
        raw.close()

        dash = app.dashboard()
        self.assertEqual(len(dash["windows"]), 1)
        self.assertEqual(dash["windows"][0]["provider"], "codex")
        self.assertEqual(dash["windows"][0]["used_percent"], 15)
        self.assertTrue(dash["providers"]["codex"]["last_run"]["ok"])

    def test_legacy_antigravity_account_migration(self):
        import sqlite3
        reset = self.start + self.week

        def seed(rows):
            if self.db_path.exists():
                self.db_path.unlink()
            with app.database() as conn:
                conn.executemany(
                    """INSERT INTO samples (sampled_at, account_id, source_key, limit_id,
                                            window_kind, duration_mins, resets_at, used_percent, provider)
                       VALUES (?, ?, 'antigravity:gemini-weekly', 'gemini', 'week', 10080, ?, ?, 'antigravity')""",
                    [(ts, acct, reset, pct) for ts, acct, pct in rows],
                )
            conn.close()
            app.database().close()
            chk = sqlite3.connect(self.db_path)
            try:
                return sorted(r[0] for r in chk.execute(
                    "SELECT DISTINCT account_id FROM samples WHERE provider = 'antigravity'"
                ))
            finally:
                chk.close()

        # Single legacy account merges cleanly with non-colliding ag:default rows.
        accounts = seed([(self.start, "ag:user-123", 12.0), (self.start + 300, "ag:default", 15.0),
                         (self.start + 600, "ag:user-123", 18.0)])
        self.assertEqual(accounts, ["ag:default"])
        dash = app.dashboard()
        self.assertEqual(len(dash["windows"][0]["samples"]), 3)
        self.assertEqual(dash["windows"][0]["used_percent"], 18.0)

        # Multiple legacy accounts and exact timestamp collisions are left untouched.
        self.assertEqual(
            seed([(self.start, "ag:user-1", 10.0), (self.start + 600, "ag:user-2", 20.0)]),
            ["ag:user-1", "ag:user-2"],
        )
        self.assertEqual(
            seed([(self.start, "ag:default", 10.0), (self.start, "ag:user-1", 12.0)]),
            ["ag:default", "ag:user-1"],
        )


class AntigravityCliTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def fake_agy(self, script_body):
        executable = Path(self.directory.name) / "agy"
        executable.write_text("#!/usr/bin/env python3\nimport json, sys, time\n" + script_body, encoding="utf-8")
        executable.chmod(0o700)
        return executable

    def test_read_limits_runs_agy_usage_json_and_parses_command_data(self):
        import antigravity
        payload = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-weekly", "window": "weekly",
                     "remaining_fraction": 0.1352439671754837, "reset_time": "2026-12-08T15:56:10Z"},
                    {"id": "gemini-5h", "window": "5h",
                     "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
                ],
            }]}},
        }
        agy = self.fake_agy(f'assert sys.argv[1:] == ["usage", "--json"]\nprint(json.dumps({payload!r}))\n')
        result = antigravity.read_limits(str(agy))
        self.assertEqual(result["accountId"], "ag:default")
        by_key = {row[2]: row for row in antigravity.parsed_samples(result, 1_800_000_000)}
        self.assertEqual(set(by_key), {"antigravity:gemini-weekly", "antigravity:gemini-5h"})
        self.assertAlmostEqual(by_key["antigravity:gemini-weekly"][9], 86.475603, places=4)
        self.assertGreater(by_key["antigravity:gemini-weekly"][8], 0)
        self.assertEqual((by_key["antigravity:gemini-5h"][8], by_key["antigravity:gemini-5h"][9]), (0, 0.0))

    def test_read_limits_errors_and_timeout(self):
        import antigravity
        with self.assertRaisesRegex(antigravity.AntigravityError, "^antigravity_unconfigured$"):
            antigravity.read_limits("")
        with self.assertRaisesRegex(antigravity.AntigravityError, "^antigravity_unavailable$"):
            antigravity.read_limits("/nonexistent/agy")

        cases = [
            ('print("Please sign in. secret-detail", file=sys.stderr)\nsys.exit(1)\n', "antigravity_auth_required"),
            ('print("internal failure", file=sys.stderr)\nsys.exit(2)\n', "antigravity_quota_unavailable"),
            ('print("not-json")\n', "antigravity_quota_unavailable"),
            ('print(json.dumps({"status": "ERROR", "command": {"name": "usage", "data": {}}}))\n',
             "antigravity_quota_unavailable"),
        ]
        for script, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(antigravity.AntigravityError, f"^{expected}$"):
                    antigravity.read_limits(str(self.fake_agy(script)))

        with patch.object(antigravity, "AGY_TIMEOUT", 0.1):
            with self.assertRaisesRegex(antigravity.AntigravityError, "^antigravity_timeout$"):
                antigravity.read_limits(str(self.fake_agy("time.sleep(5)\n")))

    def test_parse_reset_time_handles_epoch_zero_and_go_fractional_seconds(self):
        import antigravity
        self.assertEqual(antigravity.parse_reset_time("1970-01-01T00:00:00Z"), 0)
        self.assertGreater(antigravity.parse_reset_time("2026-11-22T21:47:12.12345Z"), 0)
        self.assertGreater(antigravity.parse_reset_time("2026-11-22T21:47:12.123456789+01:00"), 0)


class GrokTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "usage.sqlite"
        patcher = patch.object(app, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start = 1_800_000_000

    def report(self, **overrides):
        body = {
            "status": "ok",
            "plan": "Premium",
            "period": "weekly",
            "usedPercent": 37.5,
            "resetsAt": "2026-12-08T16:19:54Z",
            "payAsYouGo": {"mode": "unlimited", "usedCents": 0},
            "partialFailure": None,
        }
        body.update(overrides)
        return {"accountId": "grok:default", "report": body}

    def test_parsed_samples_reads_weekly_pool(self):
        import grok
        row = grok.parsed_samples(self.report(), self.start)[0]
        self.assertEqual(row[1], "grok:default")
        self.assertEqual(row[2], "grok:included:week")
        self.assertEqual(row[3], "included")
        self.assertEqual(row[6], "week")
        self.assertEqual(row[7], 10080)
        self.assertEqual(row[8], 1_796_746_794)
        self.assertEqual(row[9], 37.5)
        self.assertEqual(row[10], "grok")

        wrapped = grok.parsed_samples({
            "accountId": "grok:default",
            "report": {"ok": {"period": "weekly", "usedPercent": 63.03358613217768,
                              "resetsAtMs": 1_765_200_000_000}},
        }, self.start)[0]
        self.assertEqual(wrapped[6], "week")
        self.assertEqual(wrapped[8], 1_765_200_000)
        self.assertEqual(wrapped[9], 63.033586)

        direct = grok.parsed_samples({
            "accountId": "grok:default",
            "report": {"planUsage": {"period": "week", "usedPercent": 12, "resetsAt": 1_800_000_100}},
        }, self.start)[0]
        self.assertEqual(direct[6], "week")
        self.assertEqual(direct[7], 10080)
        self.assertEqual(direct[8], 1_800_000_100)

        partial = grok.parsed_samples(self.report(partialFailure=True), self.start)[0]
        self.assertIn("partial", partial[5])

        fractional = grok.parsed_samples(
            self.report(resetsAt="2026-12-08T16:19:54.12345Z"), self.start)[0]
        self.assertEqual(fractional[8], 1_796_746_794)

    def test_parsed_samples_rejects_unusable_reports(self):
        import grok
        cases = [
            {"accountId": "grok:default", "report": {"managedByTeam": None}},
            {"accountId": "grok:default", "report": {"type": "noBillingData"}},
            {"accountId": "grok:default", "report": {"apiKey": {}}},
            {"accountId": "grok:default", "report": {"status": "error", "period": "weekly", "usedPercent": 10, "resetsAt": "2026-12-08T16:19:54Z"}},
            {"accountId": "grok:default", "report": {"status": "ok", "plan": "Free", "period": None, "usedPercent": 0.0, "resetsAt": "2027-01-05T11:20:30Z"}},
            {"accountId": "grok:default", "report": {"ok": {"period": "weekly", "usedPercent": 101, "resetsAtMs": 1_800_000_100_000}}},
            {"accountId": "grok:default", "report": {"ok": {"period": "weekly", "usedPercent": True, "resetsAtMs": 1_800_000_100_000}}},
            {"accountId": "grok:default", "report": {"ok": {"period": "daily", "usedPercent": 10, "resetsAtMs": 1_800_000_100_000}}},
            {"accountId": "grok:default", "report": {"ok": {"period": "weekly", "usedPercent": 10}}},
        ]
        expected = [
            "grok_managed_by_team",
            "grok_no_billing_data",
            "grok_api_meter",
            "grok_quota_unavailable",
            "grok_quota_unavailable",
            "grok_quota_unavailable",
            "grok_quota_unavailable",
            "grok_quota_unavailable",
            "grok_quota_unavailable",
        ]
        for payload, status in zip(cases, expected):
            with self.subTest(status=status):
                with self.assertRaisesRegex(grok.GrokError, f"^{status}$"):
                    grok.parsed_samples(payload, self.start)

    def test_collection_stores_grok_without_changing_codex_failure(self):
        with patch.object(app, "GROK_BIN", "/usr/local/bin/grok"), \
                patch.object(app, "read_limits", side_effect=app.CollectionError("codex_unavailable")), \
                patch.object(app, "read_grok_limits", return_value=self.report()), \
                patch.object(app.time, "time", return_value=self.start):
            self.assertEqual(app.collect(), 0)  # A missing CLI is not a failed run.
            dash = app.dashboard()
        self.assertFalse(dash["providers"]["codex"]["last_run"]["ok"])
        self.assertTrue(dash["providers"]["grok"]["configured"])
        self.assertTrue(dash["providers"]["grok"]["last_run"]["ok"])
        self.assertEqual(dash["providers"]["grok"]["last_run"]["sample_count"], 1)
        window = dash["windows"][0]
        self.assertEqual(window["provider"], "grok")
        self.assertEqual(window["window_kind"], "week")
        self.assertEqual(window["used_percent"], 37.5)
        self.assertEqual(len(app.history("grok:included:week", window["resets_at"], provider="grok")), 1)


class GrokCliTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def fake_grok(self, script_body):
        executable = Path(self.directory.name) / "grok"
        executable.write_text("#!/usr/bin/env python3\nimport json, sys, time\n" + script_body, encoding="utf-8")
        executable.chmod(0o700)
        return executable

    def test_read_limits_runs_grok_usage_json(self):
        import grok
        payload = {
            "status": "ok",
            "plan": "Premium",
            "period": "weekly",
            "usedPercent": 63.03358613217768,
            "resetsAt": "2026-12-08T16:19:54Z",
            "payAsYouGo": {"mode": "unlimited", "usedCents": 0},
            "partialFailure": None,
        }
        binary = self.fake_grok(
            'assert sys.argv[1:] == ["usage", "--json"]\n'
            f'print(json.dumps({payload!r}))\n')
        result = grok.read_limits(str(binary))
        self.assertEqual(result["accountId"], "grok:default")
        self.assertEqual(result["report"], payload)
        row = grok.parsed_samples(result, 1_800_000_000)[0]
        self.assertEqual((row[6], row[8], row[9]), ("week", 1_796_746_794, 63.033586))

    def test_read_limits_maps_cli_failures(self):
        import grok
        with self.assertRaisesRegex(grok.GrokError, "^grok_unconfigured$"):
            grok.read_limits("")
        with self.assertRaisesRegex(grok.GrokError, "^grok_unavailable$"):
            grok.read_limits("/nonexistent/grok")

        cases = [
            ('print("Error: Not signed in. Run grok login --device-code", file=sys.stderr)\nsys.exit(1)\n',
             "grok_auth_required"),
            ('print("Error: `grok usage` can\'t show your plan\'s usage here yet.", file=sys.stderr)\nsys.exit(1)\n',
             "grok_usage_unavailable"),
            ('print("Usage limits are managed by your team.")\n', "grok_managed_by_team"),
            ('print("No billing data available.")\n', "grok_no_billing_data"),
            ('print("not-json")\n', "grok_quota_unavailable"),
            ('print(json.dumps(["weekly"]))\n', "grok_quota_unavailable"),
        ]
        for script, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(grok.GrokError, f"^{expected}$"):
                    grok.read_limits(str(self.fake_grok(script)))

        with patch.object(grok, "GROK_TIMEOUT", 0.1):
            with self.assertRaisesRegex(grok.GrokError, "^grok_timeout$"):
                grok.read_limits(str(self.fake_grok("time.sleep(5)\n")))


class ProviderDegradationTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = 1_800_000_000
        for name, value in (("DB_PATH", Path(self.directory.name) / "usage.sqlite"),
                            ("CODEX_BIN", ""), ("CLAUDE_BIN", ""),
                            ("AGY_BIN", ""), ("GROK_BIN", "")):
            patcher = patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(app.time, "time", return_value=self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def claude_result(self):
        return {"accountId": "claude:org", "rateLimits": {
            "five_hour": {"utilization": 0, "resets_at": None},
            "seven_day": {"utilization": 42, "resets_at": "2027-01-18T00:00:00+00:00"}}}

    def test_no_configured_provider_is_not_an_error(self):
        self.assertEqual(app.collect(), 0)
        dash = app.dashboard()
        self.assertEqual(dash["windows"], [])
        self.assertIsNone(dash["last_run"])
        for provider in app.PROVIDERS:
            self.assertEqual(dash["providers"][provider],
                             {"configured": False, "last_run": None})

    def test_missing_clis_do_not_affect_a_working_provider(self):
        missing = "/nonexistent/cli"
        with patch.object(app, "CODEX_BIN", missing), patch.object(app, "AGY_BIN", missing), \
                patch.object(app, "GROK_BIN", missing), patch.object(app, "CLAUDE_BIN", "claude"), \
                patch.object(app, "read_claude_limits", return_value=self.claude_result()):
            self.assertEqual(app.collect(), 0)
            dash = app.dashboard()
        self.assertEqual({w["provider"] for w in dash["windows"]}, {"claude"})
        for provider in ("codex", "antigravity", "grok"):
            self.assertEqual(dash["providers"][provider]["last_run"]["status"],
                             f"{provider}_unavailable")

    def test_run_fails_when_every_configured_cli_is_missing(self):
        with patch.object(app, "CLAUDE_BIN", "/nonexistent/claude"):
            self.assertEqual(app.collect(), 1)

    def test_unexpected_provider_error_is_contained(self):
        with patch.object(app, "CODEX_BIN", "codex"), patch.object(app, "CLAUDE_BIN", "claude"), \
                patch.object(app, "read_limits", side_effect=TypeError("private detail")), \
                patch.object(app, "read_claude_limits", return_value=self.claude_result()):
            self.assertEqual(app.collect(), 1)
            dash = app.dashboard()
        self.assertEqual(dash["providers"]["codex"]["last_run"]["status"], "codex_internal_error")
        self.assertTrue(dash["providers"]["claude"]["last_run"]["ok"])

    def test_claude_unused_session_is_idle_and_week_is_anchored(self):
        with patch.object(app, "CLAUDE_BIN", "claude"), \
                patch.object(app, "read_claude_limits", return_value=self.claude_result()):
            self.assertEqual(app.collect(), 0)
        five, week = app.dashboard()["windows"]
        self.assertEqual((five["window_kind"], five["idle"], five["resets_at"]), ("5h", True, 0))
        self.assertEqual((week["window_kind"], week["idle"], week["used_percent"]),
                         ("week", False, 42))
        self.assertEqual(len(app.history("claude:seven_day", week["resets_at"], "claude")), 1)


class ClaudeTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def fake_claude(self, body):
        executable = Path(self.directory.name) / "claude"
        executable.write_text(f"#!{sys.executable}\n" + """import json, sys, time
def reply(kind, body, subtype="success"):
    print(json.dumps({"type": "control_response", "response": {
        "request_id": kind, "subtype": subtype, "response": body}}))
""" + body, encoding="utf-8")
        executable.chmod(0o700)
        return str(executable)

    def test_reads_usage_without_sending_a_prompt(self):
        import claude
        result = claude.read_limits(self.fake_claude("""
sent = [json.loads(line) for line in sys.stdin]
assert [m["type"] for m in sent] == ["control_request"] * 2
print("unrelated output")
print(json.dumps({"type": "system"}))
for m in sent:
    kind = m["request"]["subtype"]
    reply(m["request_id"], {"stored_login_organization_uuid": "org"} if kind == "initialize"
          else {"rate_limits_available": True, "rate_limits": {
              "five_hour": {"utilization": 12.5, "resets_at": "2027-01-15T10:00:00.123456+00:00"},
              "seven_day": {"utilization": 104, "resets_at": "2027-01-18T00:00:00Z"},
              "seven_day_opus": None}})
"""))
        rows = claude.parsed_samples(result, 1_800_000_000)
        self.assertEqual([(r[1], r[2], r[6], r[7], r[8], r[9], r[10]) for r in rows], [
            ("claude:org", "claude:five_hour", "5h", 300, 1_800_007_200, 12.5, "claude"),
            ("claude:org", "claude:seven_day", "week", 10080, 1_800_230_400, 100.0, "claude")])

    def test_maps_cli_failures(self):
        import claude
        for binary, status in (("", "claude_unconfigured"),
                               ("/nonexistent/claude", "claude_unavailable")):
            with self.assertRaisesRegex(claude.ClaudeError, f"^{status}$"):
                claude.read_limits(binary)
        cases = [
            ('reply("initialize", {"account": {"tokenSource": "none"}})\n'
             'reply("get_usage", {"rate_limits_available": False})\n', "claude_auth_required"),
            ('reply("initialize", {"account": {"tokenSource": "apiKey"}})\n'
             'reply("get_usage", {"rate_limits_available": False})\n', "claude_no_subscription"),
            ('reply("initialize", {})\nreply("get_usage", {}, "error")\n',
             "claude_usage_unsupported"),
            ('print("not json")\nsys.exit(1)\n', "claude_quota_unavailable"),
        ]
        for script, status in cases:
            with self.subTest(status=status):
                with self.assertRaisesRegex(claude.ClaudeError, f"^{status}$"):
                    claude.read_limits(self.fake_claude(script))
        with patch.object(claude, "CLAUDE_TIMEOUT", 0.1):
            with self.assertRaisesRegex(claude.ClaudeError, "^claude_timeout$"):
                claude.read_limits(self.fake_claude("time.sleep(5)\n"))

    def test_rejects_unusable_windows(self):
        import claude
        for limits, status in (
                (None, "claude_quota_unavailable"),
                ({}, "claude_no_windows"),
                ({"five_hour": {"utilization": True, "resets_at": None}}, "claude_no_windows"),
                ({"five_hour": {"utilization": 5, "resets_at": None}}, "claude_no_windows")):
            with self.subTest(limits=limits):
                with self.assertRaisesRegex(claude.ClaudeError, f"^{status}$"):
                    claude.parsed_samples({"accountId": "a", "rateLimits": limits}, 1)


if __name__ == "__main__":
    unittest.main()
