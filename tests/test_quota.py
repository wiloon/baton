"""Offline tests for baton.quota snapshots and picks."""
import json
from pathlib import Path
import tempfile
import unittest

from baton import claude_cli, codex_cli, cursor_cli, quota

NOW = 1_793_000_000
HOUR, WEEK = 3600, 7 * 24 * 3600


def claude_event(five, week, status="allowed", limit_type="five_hour"):
    # Shape of Claude Code stream-json, 2026-10-24.
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": status, "resetsAt": NOW + 2 * HOUR, "rateLimitType": limit_type,
        "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": NOW + 2 * HOUR},
                           "seven_day": {"utilization": week, "resetsAt": NOW + 3 * 24 * HOUR}}}})


def codex_rollout(five_percent, week_percent, limit_id="codex"):
    # Shape of ~/.codex/sessions rollout lines (codex-cli 0.163.0).
    return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "limit_id": limit_id,
        "primary": {"used_percent": five_percent, "window_minutes": 300, "resets_at": NOW + HOUR},
        "secondary": {"used_percent": week_percent, "window_minutes": 10080, "resets_at": NOW + 4 * 24 * HOUR}}}})


def cursor_usage(percent, ends_in=4 * 24 * HOUR):
    # Shape of aiserver.v1.DashboardService/GetCurrentPeriodUsage, 2026-10-30.
    return {"billingCycleStart": str((NOW - HOUR) * 1000), "billingCycleEnd": str((NOW + ends_in) * 1000),
            "planUsage": {"autoPercentUsed": percent, "apiPercentUsed": 0, "totalPercentUsed": percent}}


def snapshot(five=None, week=None, week_resets_in=3 * 24 * HOUR, observed=NOW):
    windows = {}
    if five is not None:
        windows["five_hour"] = {"used": five, "resets_at": NOW + HOUR}
    if week is not None:
        windows["seven_day"] = {"used": week, "resets_at": NOW + week_resets_in}
    return {"observed_at": observed, "windows": windows}


CAPS = {"claude": 0.70, "codex": 0.95}
FIVE = {"claude": 0.90, "codex": 0.90}
EQUAL = {"claude": 0.95, "codex": 0.95}
DAY = 24 * HOUR


class ParseTests(unittest.TestCase):
    def test_claude_takes_the_last_rate_limit_event(self):
        lines = [claude_event(0.10, 0.20), '{"type":"assistant"}', claude_event(0.12, 0.21)]
        self.assertEqual(claude_cli.parse_quota_log(lines), {
            "five_hour": {"used": 0.12, "resets_at": NOW + 2 * HOUR},
            "seven_day": {"used": 0.21, "resets_at": NOW + 3 * 24 * HOUR}})

    def test_claude_rejection_marks_its_window_full(self):
        windows = claude_cli.parse_quota_log([claude_event(0.97, 0.50, status="rejected")])
        self.assertEqual(windows["five_hour"]["used"], 1.0)
        self.assertEqual(windows["seven_day"]["used"], 0.50)

    def test_codex_reads_rate_limits_from_its_session_file(self):
        with tempfile.TemporaryDirectory() as home:
            thread = "01a10000-0000-7000-8000-000000000001"
            day = Path(home, "sessions", "2026", "10", "25")
            day.mkdir(parents=True)
            (day / f"rollout-2026-10-25T10-00-00-{thread}.jsonl").write_text(
                codex_rollout(1.0, 10.0) + "\n" + codex_rollout(2.0, 11.0) + "\n")
            run_log = [json.dumps({"type": "thread.started", "thread_id": thread}), '{"type":"turn.completed"}']
            self.assertEqual(codex_cli.parse_quota_in(run_log, home), {
                "five_hour": {"used": 0.02, "resets_at": NOW + HOUR},
                "seven_day": {"used": 0.11, "resets_at": NOW + 4 * 24 * HOUR}})

    def test_codex_ignores_another_limit_bucket_in_its_output(self):
        other = codex_rollout(50.0, 60.0, "codex_other")
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(codex_cli.parse_quota_in([codex_rollout(1.0, 10.0), other], home), {
                "five_hour": {"used": 0.01, "resets_at": NOW + HOUR},
                "seven_day": {"used": 0.10, "resets_at": NOW + 4 * 24 * HOUR}})
            self.assertEqual(codex_cli.parse_quota_in([other], home), {})

    def test_codex_accepts_rate_limits_without_a_limit_id(self):
        line = json.dumps({"rate_limits": {"primary": {"used_percent": 3.0, "window_minutes": 300,
                                                       "resets_at": NOW + HOUR}}})
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(codex_cli.parse_quota_in([line], home),
                             {"five_hour": {"used": 0.03, "resets_at": NOW + HOUR}})

    def test_codex_ignores_another_limit_bucket_in_its_rollout_file(self):
        with tempfile.TemporaryDirectory() as home:
            thread = "01a10000-0000-7000-8000-000000000002"
            day = Path(home, "sessions", "2026", "10", "25")
            day.mkdir(parents=True)
            (day / f"rollout-2026-10-25T10-00-00-{thread}.jsonl").write_text(
                codex_rollout(50.0, 60.0, "codex_other") + "\n")
            run_log = [json.dumps({"type": "thread.started", "thread_id": thread}), codex_rollout(1.0, 10.0)]
            self.assertEqual(codex_cli.parse_quota_in(run_log, home), {
                "five_hour": {"used": 0.01, "resets_at": NOW + HOUR},
                "seven_day": {"used": 0.10, "resets_at": NOW + 4 * 24 * HOUR}})

    def test_cursor_usage_is_its_weekly_window(self):
        self.assertEqual(cursor_cli.parse_usage(cursor_usage(2.25)),
                         {"seven_day": {"used": 0.0225, "resets_at": NOW + 4 * 24 * HOUR}})

    def test_cursor_usage_without_a_plan_gives_no_window(self):
        for payload in ({}, {"planUsage": {}}, {"billingCycleEnd": "x", "planUsage": {"totalPercentUsed": 1}}):
            self.assertEqual(cursor_cli.parse_usage(payload), {})

    def test_cursor_refresh_reads_the_login_and_records_the_snapshot(self):
        with tempfile.TemporaryDirectory() as state:
            auth = Path(state, "auth.json")
            auth.write_text(json.dumps({"accessToken": "tok"}))
            seen = {}

            def fetch(token):
                seen["token"] = token
                return cursor_usage(40)
            windows = cursor_cli.refresh_quota(state, NOW, auth, fetch)
            self.assertEqual(seen["token"], "tok")
            self.assertEqual(windows["seven_day"]["used"], 0.4)
            self.assertEqual(quota.load(state, "cursor")["windows"]["seven_day"]["observed_at"], NOW)

    def test_cursor_refresh_without_a_login_records_nothing(self):
        with tempfile.TemporaryDirectory() as state:
            self.assertEqual(cursor_cli.refresh_quota(state, NOW, Path(state, "auth.json"), None), {})
            self.assertIsNone(quota.load(state, "cursor"))

    def test_cursor_refresh_reads_a_login_kept_in_the_secret_store(self):
        with tempfile.TemporaryDirectory() as state:
            auth = Path(state, "auth.json")
            auth.write_text(json.dumps({"storedIn": "os-secret-store"}))
            seen = {}

            def fetch(token):
                seen["token"] = token
                return cursor_usage(15)
            windows = cursor_cli.refresh_quota(state, NOW, auth, fetch,
                                           lambda: json.dumps({"accessToken": "kept", "refreshToken": "r"}) + "\n")
            self.assertEqual(seen["token"], "kept")
            self.assertEqual(windows["seven_day"]["used"], 0.15)

    def test_cursor_refresh_fails_loudly_when_the_stored_login_is_unreadable(self):
        for lookup in (lambda: None, lambda: "", lambda: "not json", lambda: '{"refreshToken": "r"}'):
            with tempfile.TemporaryDirectory() as state:
                auth = Path(state, "auth.json")
                auth.write_text(json.dumps({"storedIn": "os-secret-store"}))
                quota.record(state, "cursor", {"seven_day": {"used": 0.002, "resets_at": NOW + HOUR}}, NOW - HOUR)
                with self.assertRaises(cursor_cli.LoginUnreadable):
                    cursor_cli.refresh_quota(state, NOW, auth, lambda token: self.fail("fetched"), lookup)
                self.assertEqual(json.loads(Path(state, "credential-cursor.json").read_text())["result"], "probe_failed")
                self.assertEqual(quota.load(state, "cursor")["observed_at"], NOW - HOUR)

    def test_cursor_auth_file_without_any_token_fails_loudly(self):
        with tempfile.TemporaryDirectory() as state:
            auth = Path(state, "auth.json")
            for content in ("{}", "not json"):
                auth.write_text(content)
                with self.assertRaises(cursor_cli.LoginUnreadable):
                    cursor_cli.access_token(auth, lambda: self.fail("looked up"))

    def test_cursor_signed_out_is_no_login(self):
        with tempfile.TemporaryDirectory() as state:
            auth = Path(state, "auth.json")
            auth.write_text(json.dumps({"signedOut": True}))
            self.assertIsNone(cursor_cli.access_token(auth, lambda: self.fail("looked up")))

    def test_output_without_quota_data_records_nothing(self):
        self.assertEqual(claude_cli.parse_quota_log(["not json", '{"type":"result"}']), {})
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(codex_cli.parse_quota_in(['{"type":"thread.started","thread_id":"missing"}'], home), {})


class RecordTests(unittest.TestCase):
    def test_late_observation_does_not_overwrite_newer_window(self):
        with tempfile.TemporaryDirectory() as state:
            quota.record(state, 'codex', {'five_hour': {'used': .4, 'resets_at': NOW + HOUR}}, NOW)
            quota.record(state, 'codex', {'five_hour': {'used': .1, 'resets_at': NOW + HOUR},
                                          'seven_day': {'used': .2, 'resets_at': NOW + WEEK}}, NOW - 60)
            stored = quota.load(state, 'codex')
            self.assertEqual(stored['windows']['five_hour']['used'], .4)
            self.assertEqual(stored['windows']['seven_day']['used'], .2)
            self.assertEqual(stored['observed_at'], NOW)

    def test_new_windows_merge_into_the_stored_snapshot(self):
        with tempfile.TemporaryDirectory() as state:
            quota.record(state, "claude", {"five_hour": {"used": 0.3, "resets_at": NOW + HOUR},
                                           "seven_day": {"used": 0.4, "resets_at": NOW + WEEK}}, NOW)
            quota.record(state, "claude", {"five_hour": {"used": 0.5, "resets_at": NOW + HOUR}}, NOW + 60)
            stored = json.loads(Path(state, "quota-claude.json").read_text())
            self.assertEqual(stored["windows"]["five_hour"]["used"], 0.5)
            self.assertEqual(stored["windows"]["seven_day"]["used"], 0.4)
            self.assertEqual(stored["windows"]["seven_day"]["observed_at"], NOW)
            self.assertEqual(stored["windows"]["five_hour"]["observed_at"], NOW + 60)
            self.assertEqual(stored["observed_at"], NOW + 60)

    def test_stale_until_observed_or_probed_recently(self):
        with tempfile.TemporaryDirectory() as state:
            self.assertTrue(quota.stale(state, "codex", NOW, 30))
            quota.record(state, "codex", {"five_hour": {"used": 0.1, "resets_at": NOW + HOUR}}, NOW - 40 * 60)
            self.assertTrue(quota.stale(state, "codex", NOW, 30))
            quota.mark_probed(state, "codex", NOW - 10 * 60)
            self.assertFalse(quota.stale(state, "codex", NOW, 30))


class PickTests(unittest.TestCase):
    def pick(self, snapshots, order=("claude", "codex"), current=None, prefer=(), caps=CAPS):
        return quota.pick(list(order), snapshots, caps, FIVE, now=NOW, current=current,
                          prefer=prefer)[0]

    def full_caps(self, snapshots, order=("a", "b")):
        """(chosen, summary) for vendors whose cap is 1.0."""
        return quota.pick(list(order), snapshots, dict.fromkeys(order, 1.0),
                          dict.fromkeys(order, 0.99), now=NOW)

    def test_quota_about_to_reset_is_used_first(self):
        snapshots = {"A": snapshot(week=0.90, week_resets_in=4 * HOUR),   # 60%/d
                     "B": snapshot(week=0.30, week_resets_in=4 * DAY)}    # 17.5%/d
        self.assertEqual(self.full_caps(snapshots, order=("B", "A"))[0], "A")

    def test_a_sooner_reset_wins_outside_the_margin(self):
        snapshots = {"a": snapshot(week=0.90, week_resets_in=2 * HOUR),
                     "b": snapshot(week=0.90, week_resets_in=HOUR)}
        self.assertEqual(self.full_caps(snapshots)[0], "b")

    def test_a_reset_closer_than_the_floor_counts_as_the_floor(self):
        snapshots = {"a": snapshot(week=0.90, week_resets_in=60),
                     "b": snapshot(week=0.90, week_resets_in=240)}
        chosen, summary = self.full_caps(snapshots)
        self.assertEqual(summary, "a=2880.0%/d b=2880.0%/d")   # 0.10 / 300 s, not / 60 s
        self.assertEqual(chosen, "a")
        self.assertEqual(self.full_caps(snapshots, order=("b", "a"))[0], "b")

    def test_the_vendor_behind_its_weekly_pace_wins(self):
        # 4 of 7 days left: 3/7 of the week has passed.
        snapshots = {"claude": snapshot(week=0.50, week_resets_in=4 * 24 * HOUR),   # 0.71 of its cap
                     "codex": snapshot(week=0.30, week_resets_in=4 * 24 * HOUR)}    # 0.32 of its cap
        self.assertEqual(self.pick(snapshots), "codex")

    def test_the_owner_share_of_claude_is_never_used(self):
        self.assertEqual(self.pick({"claude": snapshot(week=0.71), "codex": snapshot(week=0.90)}), "codex")
        self.assertIsNone(self.pick({"claude": snapshot(week=0.71), "codex": snapshot(week=0.96)}))

    def test_a_nearly_full_five_hour_window_is_skipped(self):
        self.assertEqual(self.pick({"claude": snapshot(five=0.91, week=0.0), "codex": snapshot(week=0.5)}), "codex")

    def test_five_hour_pressure_weighs_against_the_vendor(self):
        snapshots = {"a": snapshot(five=0.70, week=0.50), "b": snapshot(five=0.10, week=0.50)}
        self.assertEqual(self.full_caps(snapshots)[0], "a")
        snapshots["a"] = snapshot(five=0.85, week=0.50)
        self.assertEqual(self.full_caps(snapshots)[0], "b")

    def test_a_window_past_its_reset_counts_as_empty(self):
        old = {"observed_at": NOW - WEEK, "windows": {"seven_day": {"used": 0.99, "resets_at": NOW - 60}}}
        chosen, summary = quota.pick(["claude", "codex"],
                                     {"claude": old, "codex": snapshot(week=0.90)}, CAPS, FIVE, now=NOW)
        self.assertEqual(chosen, "claude")
        self.assertIn("claude=10.0%/d", summary)

    def test_a_vendor_without_a_live_weekly_reading_is_on_pace_with_its_own_cap(self):
        resetting_now = snapshot(week=0.99, week_resets_in=0)
        for snap in (None, snapshot(five=0.10), resetting_now):
            summary = quota.pick(["claude", "codex"], {"claude": snap}, CAPS, FIVE, now=NOW)[1]
            self.assertEqual(summary, "claude=10.0%/d codex=13.6%/d", snap)

    def test_a_five_hour_only_snapshot_still_blocks_and_weighs(self):
        summary = quota.pick(["claude"], {"claude": snapshot(five=0.80)}, CAPS, FIVE, now=NOW)[1]
        self.assertEqual(summary, "claude=9.0%/d")
        self.assertEqual(quota.pick(["claude"], {"claude": snapshot(five=0.90)}, CAPS, FIVE, now=NOW),
                         (None, "claude=blocked(5h 90% >= 90%)"))

    def test_unknown_vendors_are_neutral_and_ties_keep_pool_order(self):
        self.assertEqual(self.pick({}, caps=EQUAL), "claude")
        self.assertEqual(self.pick({}, order=("codex", "claude"), caps=EQUAL), "codex")

    def test_unknown_vendors_with_a_higher_cap_win_outside_the_margin(self):
        self.assertEqual(self.pick({}, caps={"claude": 0.90, "codex": 0.95}), "codex")

    def test_the_current_vendor_stays_while_within_its_limits(self):
        snapshots = {"claude": snapshot(week=0.60), "codex": snapshot(week=0.10)}
        self.assertEqual(self.pick(snapshots, current="claude"), "claude")
        snapshots["claude"] = snapshot(week=0.70)
        self.assertEqual(self.pick(snapshots, current="claude"), "codex")

    def test_preference_wins_within_tolerance(self):
        # codex's rate is 0.96 of claude's: inside the margin, so order decides.
        snapshots = {"claude": snapshot(week=0.50), "codex": snapshot(week=0.52)}
        caps = {"claude": 1.0, "codex": 1.0}
        self.assertEqual(self.pick(snapshots, caps=caps), "claude")
        self.assertEqual(self.pick(snapshots, prefer=["codex", "claude"], caps=caps), "codex")

    def test_headroom_wins_outside_tolerance(self):
        # codex's rate is 0.94 of claude's: outside the margin.
        snapshots = {"claude": snapshot(week=0.50), "codex": snapshot(week=0.53)}
        caps = {"claude": 1.0, "codex": 1.0}
        self.assertEqual(self.pick(snapshots, prefer=["codex", "claude"], caps=caps), "claude")

    def test_caps_still_block_a_preferred_vendor(self):
        snapshots = {"claude": snapshot(week=0.50), "codex": snapshot(five=0.95, week=0.10)}
        self.assertEqual(self.pick(snapshots, prefer=["codex"]), "claude")
        self.assertIsNone(self.pick({"codex": snapshot(week=0.96)}, order=("codex",), prefer=["codex"]))

    def test_no_preference_is_todays_order_and_unknown_names_are_ignored(self):
        self.assertEqual(self.pick({}, prefer=(), caps=EQUAL), "claude")
        self.assertEqual(self.pick({}, prefer=["cursor"], caps=EQUAL), "claude")
        self.assertEqual(self.pick({}, prefer=["cursor", "codex"], caps=EQUAL), "codex")
        self.assertEqual(self.pick({}, current="claude", prefer=["codex"], caps=EQUAL), "claude")

    def test_the_summary_explains_the_choice(self):
        chosen, summary = quota.pick(["claude", "codex"], {"claude": snapshot(week=0.71)}, CAPS,
                                     FIVE, now=NOW, current=None)
        self.assertEqual(chosen, "codex")
        self.assertIn("claude=blocked(week 71% >= cap 70%)", summary)
        self.assertIn("codex=13.6%/d", summary)


if __name__ == "__main__":
    unittest.main()


def test_storage_lock_serializes_processes_and_preserves_merged_windows(tmp_path):
    import subprocess
    import sys
    import time
    state = str(tmp_path)
    marker = tmp_path/'writer-started'
    script = '''
from baton import quota
from pathlib import Path
import sys
Path(sys.argv[2]).touch()
quota.record(sys.argv[1], 'codex', {'seven_day': {'used': .3, 'resets_at': 9999999999}}, 200)
'''
    with quota.locked(state, 'codex'):
        writer = subprocess.Popen([sys.executable, '-c', script, state, str(marker)])
        try:
            deadline = time.monotonic()+5
            while not marker.exists() and time.monotonic()<deadline:
                time.sleep(.01)
            assert marker.exists()
            try:
                writer.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError('writer bypassed the storage lock')
            # Write the other window while owning the same transaction lock.
            # The child must load this generation only after it acquires the lock.
            (tmp_path/'quota-codex.json').write_text(json.dumps({'observed_at':100, 'windows': {
                'five_hour':dict(used=.2,resets_at=9999999999,observed_at=100)}}))
        except BaseException:
            writer.kill(); writer.wait()
            raise
    try:
        assert writer.wait(timeout=5) == 0
    finally:
        if writer.poll() is None:
            writer.kill(); writer.wait()
    windows = quota.load(state, 'codex')['windows']
    assert windows['five_hour']['used'] == .2
    assert windows['seven_day']['used'] == .3
