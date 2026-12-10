"""baton.settle: how a run ends (run count, cooldown file, quota, runner.log) and the
quota probe, ported from the settle half of tests/cooldown.sh. Telegram has no
credentials here, so a notification is a `title | text` line followed by `notify failed`."""
from conftest import runner_log
import re
import json
import os
from pathlib import Path
import stat
import sys
import time
from types import SimpleNamespace

import pytest

from baton import cursor_cli, settle
from conftest import probing

PROBE_CLI = f"""#!{sys.executable}
import os, pathlib, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
(fake / "args.json").write_text(__import__("json").dumps(sys.argv[1:]))
with (fake / "calls").open('a') as f:
    f.write('call\\n')
(fake / "env.json").write_text(__import__("json").dumps(dict(os.environ)))
sys.stdout.write(os.environ.get("FAKE_OUT", ""))
sys.exit(int(os.environ.get("FAKE_RC", "0")))
"""


def unlabelled(line):
    """A runner.log line without its time and its [owner/name] label, which every line carries."""
    _, _, label, message = line.split(" ", 3)
    assert re.fullmatch(r"\[[^/]+/[^/]+\]", label), line
    return message


@pytest.fixture

def probe_cli(gh, tmp_path, monkeypatch):
    fake = tmp_path / "fake"
    fake.mkdir()
    for name in ("claude", "codex"):
        path = Path(gh.root.parent / "stubs" / name)
        path.write_text(PROBE_CLI)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    timeout = gh.root.parent / "stubs" / "timeout"   # `timeout --kill-after=10 2m CMD`
    timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    monkeypatch.setenv("FAKE_DIR", str(fake))
    return fake


def log(tmp_path):
    return [unlabelled(line) for line in runner_log(tmp_path / "logs").splitlines() if line]


def run(tmp_path, status, **kwargs):
    arguments = dict(vendor="codex", rc=1, log="", tag="t", deadline="", outcome="")
    arguments.update(kwargs)
    return settle.settle(str(tmp_path / "state"), arguments.pop("vendor"), status, arguments.pop("rc"),
                         arguments.pop("log"), arguments.pop("tag"), arguments.pop("deadline"),
                         arguments.pop("outcome"), **arguments)


def test_runs_are_counted_per_vendor_and_day(gh, tmp_path):
    state = tmp_path / "state"
    settle.count_run(str(state), "claude", "2026-10-27")
    settle.count_run(str(state), "claude", "2026-10-27")
    settle.count_run(str(state), "codex", "2026-10-27")
    (state / "cursor-runs-2026-10-27").write_text("500\n")
    settle.count_run(str(state), "cursor", "2026-10-27")
    assert (state / "runs-2026-10-27").read_text() == "2\n"
    assert (state / "codex-runs-2026-10-27").read_text() == "1\n"
    assert (state / "cursor-runs-2026-10-27").read_text() == "501\n"   # no cap, however high


def test_success_changes_nothing(gh, tmp_path):
    assert run(tmp_path, "success", rc=0, outcome="REVIEW: pass") == (0, "REVIEW: pass", "")
    assert log(tmp_path) == ["t: vendor=codex outcome=success rc=0"]
    assert not (tmp_path / "state" / "codex-cooldown-until").exists()


@pytest.mark.parametrize("status, outcome, expected", [
    ("failure", "", "RESULT: failed codex failure rc=1 (log /l)"),
    ("timeout", "", "RESULT: failed codex timeout rc=1 (log /l)"),
    ("failure", "RESULT: failed no reply", "RESULT: failed codex failure rc=1: no reply (log /l)"),
])
def test_failures_rewrite_the_outcome_and_rest_nothing(gh, tmp_path, status, outcome, expected):
    assert run(tmp_path, status, log="/l", outcome=outcome) == (1, expected, "")
    assert not (tmp_path / "state" / "codex-cooldown-until").exists()


def test_quota_rests_the_vendor_and_notifies(gh, tmp_path):
    rc, outcome, defer = run(tmp_path, "quota", log="/l", deadline="1999999999", outcome="REVIEW: pass")
    assert (rc, outcome, defer) == (75, "REVIEW: pass", "quota exhausted; cooldown until epoch 1999999999")
    assert (tmp_path / "state" / "codex-cooldown-until").read_text() == "1999999999\n"
    assert log(tmp_path)[:2] == ["t: vendor=codex outcome=quota rc=1 reset=1999999999",
                                 "t: codex quota exhausted | Paused until epoch 1999999999; see /l"]


def test_a_quota_cooldown_ends_when_the_saved_windows_reset(gh, tmp_path):
    """Cursor said "resets in 1 day" while its API had the week resetting in three hours."""
    from baton import quota
    state = tmp_path / "state"
    now = int(time.time())
    quota.record(str(state), "cursor", {"seven_day": {"used": 0.996, "resets_at": now + 3 * 3600}}, now)
    rc, _, defer = run(tmp_path, "quota", vendor="cursor", deadline=str(now + 86400))
    assert (rc, defer) == (75, f"quota exhausted; cooldown until epoch {now + 3 * 3600}")
    assert (state / "cursor-cooldown-until").read_text() == f"{now + 3 * 3600}\n"
    assert f"t: cursor quota windows reset by epoch {now + 3 * 3600}, before the error text's {now + 86400}" in log(tmp_path)


def test_an_analyst_or_advisor_quota_failure_rests_only_until_the_saved_reset(tmp_path):
    from baton import quota, vendor_policy
    state = tmp_path / "state"
    now = int(time.time())
    quota.record(str(state), "cursor", {"seven_day": {"used": 0.996, "resets_at": now + 3 * 3600}}, now)
    vendor_policy.observe_failure(str(state), "cursor", {"state": "quota", "cooldown_until": now + 86400}, now)
    assert (state / "cursor-cooldown-until").read_text() == f"{now + 3 * 3600}\n"


def test_an_auth_failure_without_a_usable_deadline_records_the_login_and_no_cooldown(tmp_path):
    from baton import quota, vendor_policy
    state = tmp_path / "state"
    state.mkdir()
    now = int(time.time())
    for until in (None, now - 5):
        vendor_policy.observe_failure(str(state), "codex", {"state": "auth", "cooldown_until": until}, now)
    assert not (state / "codex-cooldown-until").exists()
    assert quota.credential_expired(str(state), "codex")


def test_a_quota_cooldown_waits_for_every_window(gh, tmp_path):
    """The latest window reset bounds the cooldown; a missing window leaves the error text's deadline."""
    from baton import quota
    state = str(tmp_path / "state")
    now = int(time.time())
    quota.record(state, "codex", {"five_hour": {"used": 1.0, "resets_at": now + 600},
                                  "seven_day": {"used": 0.5, "resets_at": now + 5 * 86400}}, now)
    assert quota.quota_deadline(state, "codex", str(now + 3600), now) == str(now + 3600)
    assert quota.quota_deadline(state, "codex", str(now + 6 * 86400), now) == str(now + 5 * 86400)
    assert quota.quota_deadline(state, "codex", "", now) == str(now + 5 * 86400)
    quota.record(state, "claude", {"five_hour": {"used": 1.0, "resets_at": now + 600}}, now)
    assert quota.quota_deadline(state, "claude", str(now + 3600), now) == str(now + 3600)
    assert quota.quota_deadline(state, "agy", str(now + 3600), now) == str(now + 3600)   # nothing saved


def test_auth_notifies_how_to_log_in_again(gh, tmp_path):
    rc, _, defer = run(tmp_path, "auth", deadline="123")
    assert (rc, defer) == (75, "authentication failed; cooldown until epoch 123")
    state = tmp_path / "state"
    assert log(tmp_path)[:2] == [
        "t: vendor=codex outcome=auth rc=1 retry=123 ",
        f"t: codex auth failure | Log codex in again on the runner host, then rm {state}/codex-cooldown-until "
        "to resume before epoch 123."]


def test_busy_defers_without_telegram(gh, tmp_path):
    rc, _, defer = run(tmp_path, "busy", deadline="456")
    assert (rc, defer) == (75, "model at capacity; cooldown until epoch 456")
    assert log(tmp_path) == ["t: vendor=codex outcome=busy rc=1 retry=456"]


@pytest.mark.parametrize("status, recorded", [("success", "authenticated"), ("auth", "auth_expired"),
                                              ("failure", None)])
def test_credential_follows_the_status_only_when_asked(gh, tmp_path, status, recorded):
    path = tmp_path / "state" / "credential-codex.json"
    run(tmp_path, status, rc=0, deadline="1")
    assert not path.exists()
    run(tmp_path, status, rc=0, deadline="1", credential=True)
    assert (json.loads(path.read_text())["result"] if path.exists() else None) == recorded


def test_the_quota_a_run_reported_is_kept(gh, tmp_path):
    log_file = tmp_path / "claude.jsonl"
    log_file.write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.3, "resetsAt": 1793027400}}}}) + "\n")
    run(tmp_path, "success", vendor="claude", rc=0, log=str(log_file))
    snapshot = json.loads((tmp_path / "state" / "quota-claude.json").read_text())
    assert snapshot["windows"]["five_hour"]["used"] == pytest.approx(0.3)


# --- probe -------------------------------------------------------------------------------

def test_a_claude_probe_records_quota_and_a_working_login(gh, tmp_path, probe_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUT", json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": 1793027400}}}}) + "\n")
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "haiku-test")
    state = tmp_path / "state"
    args = json.loads((probe_cli / "args.json").read_text())
    assert args[:4] == ["-p", "Reply with the word ok.", "--model", "haiku-test"]
    assert json.loads((state / "credential-claude.json").read_text())["result"] == "authenticated"
    assert json.loads((state / "quota-claude.json").read_text())["probed_at"] > 0
    assert log(tmp_path)[-1].startswith("quota probe claude: authenticated windows=five_hour duration=")


@pytest.mark.parametrize("model, extra", [
    ("gpt-6.1-terra", ["-m", "gpt-6.1-terra", "-c", 'model_reasoning_effort="low"']), ("", [])])
def test_a_codex_probe_has_no_usable_credentials_and_runs_the_chosen_model_at_low_effort(
        gh, tmp_path, probe_cli, model, extra):
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "codex", model)
    env = json.loads((probe_cli / "env.json").read_text())
    assert (env["GH_TOKEN"], env["GITHUB_TOKEN"], env["GIT_SSH_COMMAND"]) == ("invalid", "invalid", "/bin/false")
    args = json.loads((probe_cli / "args.json").read_text())
    base = ["exec", "--ignore-user-config", "--ignore-rules", "-s", "read-only", "--skip-git-repo-check",
            "-C", args[args.index("-C") + 1], "--json"]
    assert args == base + extra + ["Reply with the word ok."]


@pytest.mark.parametrize("out, rc, result", [
    ("Failed to authenticate: OAuth session expired\n", 1, "auth_expired"),
    ("boom\n", 1, "probe_failed"),
    ("ok\n", 0, "authenticated"),
])
def test_a_probe_classifies_the_login(gh, tmp_path, probe_cli, monkeypatch, out, rc, result):
    monkeypatch.setenv("FAKE_OUT", out)
    monkeypatch.setenv("FAKE_RC", str(rc))
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "m")
    assert json.loads((tmp_path / "state" / "credential-claude.json").read_text())["result"] == result


def test_a_probe_that_hits_the_usage_limit_rests_the_vendor_until_the_reset(gh, tmp_path, probe_cli, monkeypatch):
    import datetime
    monkeypatch.setenv("FAKE_OUT", json.dumps({"type": "error", "message": "You've hit your usage limit. "
                                               "Try again at Dec 13th, 2033 10:37 PM."}) + "\n")
    monkeypatch.setenv("FAKE_RC", "1")
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "codex", "")
    until = int(datetime.datetime(2033, 12, 13, 22, 37).timestamp())
    assert (tmp_path / "state" / "codex-cooldown-until").read_text().strip() == str(until)
    assert f"quota probe codex: quota exhausted; cooldown until epoch {until}" in log(tmp_path)


def test_a_cursor_probe_refreshes_from_the_usage_api_without_running_an_agent(gh, tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(cursor_cli, "refresh_quota", lambda state, now: {"seven_day": {"used": 0.4, "resets_at": 1999999999}})
    settle.probe(str(state), str(tmp_path / "logs"), "cursor", "haiku")
    assert "quota cursor: week 40%" in runner_log(tmp_path / "logs")
    assert json.loads((state / "quota-cursor.json").read_text())["probed_at"] > 0
    assert not list((tmp_path / "logs").glob("*quota-probe*"))


def test_independent_quota_worker_only_probes_stale_data_and_rechecks_under_lock(gh, tmp_path, probe_cli, monkeypatch):
    from dataclasses import replace
    from baton import quota, quota_worker, session
    env = session.resolve()
    c = replace(env.config, quota=replace(env.config.quota, vendor_pool=('codex',), vendor_extra=()))
    state = c.paths.state
    now = int(time.time())
    windows = {name: dict(used=.2, resets_at=now+10000) for name in ('five_hour', 'seven_day')}
    monkeypatch.setenv('FAKE_OUT', json.dumps({'rate_limits': {
        'primary': {'used_percent': 20, 'window_minutes': 300, 'resets_at': now+10000},
        'secondary': {'used_percent': 20, 'window_minutes': 10080, 'resets_at': now+10000}}}))
    # Another probe holds the lock: no CLI, and the backoff record stays as it was.
    backoff = state/'quota-probes/codex.json'
    backoff.parent.mkdir(parents=True, exist_ok=True)
    backoff.write_text('{"failures": 1, "next_attempt": 0}')
    with probing(state, 'codex'):
        assert quota_worker.run(c)[0]['state'] == 'deferred'
        assert settle.probe(str(state), str(c.paths.logs), 'codex', 'm') is False
    assert not (probe_cli/'calls').exists()
    assert backoff.read_text() == '{"failures": 1, "next_attempt": 0}'
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    assert (probe_cli/'calls').read_text().splitlines() == ['call']
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    assert (probe_cli/'calls').read_text().splitlines() == ['call']
    # The observation expires, but a workload completes while this worker is
    # selecting the vendor. The recheck after acquiring the probe lock must win.
    old = quota.load(state, 'codex')
    old['observed_at'] = now - 3600
    for window in old['windows'].values():
        window['observed_at'] = now - 3600
    quota.atomic_json(state/'quota-codex.json', old)
    original = settle.probe
    def racing(*args, **kwargs):
        quota.record(state, 'codex', windows, time.time())
        return original(*args, **kwargs)
    monkeypatch.setattr(settle, 'probe', racing)
    quota_worker.run(c)
    assert (probe_cli/'calls').read_text().splitlines() == ['call']


def test_the_quota_worker_probes_codex_on_the_configured_model_and_records_both_windows(gh, tmp_path, probe_cli, monkeypatch):
    from dataclasses import replace
    from baton import config, quota, quota_worker
    from conftest import full_text, with_codex_probe_line
    path = tmp_path / "probe-config.toml"
    path.write_text(with_codex_probe_line(full_text(), 'quota_probe_model = "codex_terra"\n'))
    loaded = config.load(path, home=tmp_path)
    c = replace(loaded, quota=replace(loaded.quota, vendor_pool=('codex',), vendor_extra=()))
    _codex_out(monkeypatch, int(time.time()), limit_id='codex')
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    args = json.loads((probe_cli / 'args.json').read_text())
    assert args[args.index('-m') + 1] == 'gpt-6.1-terra'
    assert set(quota.load(c.paths.state, 'codex')['windows']) == {'five_hour', 'seven_day'}


def test_independent_quota_worker_backs_off_missing_data_without_faking_freshness(gh, tmp_path, probe_cli):
    from dataclasses import replace
    from baton import quota, quota_worker, session
    c = replace(session.resolve().config, quota=replace(session.resolve().config.quota,
                vendor_pool=('codex',), vendor_extra=()))
    assert quota_worker.run(c)[0]['state'] == 'probe_incomplete'
    assert quota_worker.run(c)[0]['state'] == 'deferred'
    assert (probe_cli/'calls').read_text().splitlines() == ['call']
    assert not quota.fresh(c.paths.state, 'codex', time.time(), 30)
    assert not quota.load(c.paths.state, 'codex').get('observed_at')
    # A normal call supplies the missing quota and clears the failed-probe backoff.
    quota.record(c.paths.state, 'codex', {n:dict(used=.2,resets_at=time.time()+10000)
                 for n in ('five_hour','seven_day')}, time.time())
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    assert not (c.paths.state/'quota-probes/codex.json').exists()


# ---- the worker reads the quota module's status (#440) ----

def _worker_config(vendor):
    from dataclasses import replace
    from baton import session
    config = session.resolve().config
    return replace(config, quota=replace(config.quota, vendor_pool=(vendor,), vendor_extra=()))


def _good_windows(now, observed=None):
    observed = now if observed is None else observed
    return {n: dict(used=.2, resets_at=now + 10000, observed_at=observed) for n in ("five_hour", "seven_day")}


def _codex_out(monkeypatch, now, limit_id=None):
    monkeypatch.setenv('FAKE_OUT', json.dumps({'rate_limits': {**({'limit_id': limit_id} if limit_id else {}),
        'primary': {'used_percent': 20, 'window_minutes': 300, 'resets_at': now + 10000},
        'secondary': {'used_percent': 20, 'window_minutes': 10080, 'resets_at': now + 10000}}}))


@pytest.mark.parametrize("case", ["non-dict", "malformed-window", "aged-with-string-probed-at"])
def test_the_worker_repairs_an_invalid_probe_run_snapshot(gh, tmp_path, probe_cli, monkeypatch, case):
    from baton import quota, quota_worker
    c = _worker_config('codex')
    state, now = c.paths.state, int(time.time())
    _codex_out(monkeypatch, now)
    state.mkdir(parents=True, exist_ok=True)
    saved = {
        "non-dict": "[1, 2]",
        "malformed-window": json.dumps({"windows": {"five_hour": "x", "seven_day": _good_windows(now)["seven_day"]}}),
        "aged-with-string-probed-at": json.dumps({"probed_at": "x", "windows": {
            **_good_windows(now, now - 7200), "extra": "x"}}),
    }[case]
    (state / 'quota-codex.json').write_text(saved)
    quota.credential(str(state), 'codex', 'authenticated', now)
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    assert (probe_cli / 'calls').read_text().splitlines() == ['call']
    assert quota.reading(str(state), 'codex', time.time(), 30).status == 'fresh'


def test_the_worker_and_the_status_read_judge_the_same_windows(gh, tmp_path, probe_cli):
    from baton import quota, quota_worker
    c = _worker_config('codex')
    state, now = c.paths.state, int(time.time())
    state.mkdir(parents=True, exist_ok=True)
    (state / 'quota-codex.json').write_text(json.dumps({"windows": {**_good_windows(now), "extra": "x"}}))
    quota.credential(str(state), 'codex', 'authenticated', now)
    assert quota_worker.run(c)[0]['state'] == 'fresh'
    assert not (probe_cli / 'calls').exists()
    assert quota.reading(str(state), 'codex', time.time(), 30).status == 'fresh'


@pytest.fixture
def cursor_worker(gh, monkeypatch):
    from baton import quota
    c = _worker_config('cursor')
    state = c.paths.state
    state.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    quota.credential(str(state), 'cursor', 'authenticated', now)
    calls = []
    outcome = {"fail": False}

    def refresh(s, at):
        calls.append(at)
        if outcome["fail"]:
            raise OSError("api down")
        window = {"seven_day": {"used": outcome.get("used", 0.4), "resets_at": at + 10000}}
        quota.record(s, "cursor", window, at)
        return window
    monkeypatch.setattr(cursor_cli, "refresh_quota", refresh)
    return SimpleNamespace(config=c, state=state, now=now, calls=calls, outcome=outcome,
                           retry=state / 'quota-probes' / 'cursor.json')


def _cursor_snapshot(cw, probed_ago, windows=None):
    now = cw.now
    (cw.state / 'quota-cursor.json').write_text(json.dumps({
        "probed_at": now - probed_ago,
        "windows": windows if windows is not None else {
            "seven_day": dict(used=.1, resets_at=now + 10000, observed_at=now)}}))


def test_the_worker_refreshes_an_api_vendor_once_its_last_attempt_is_old_enough(cursor_worker):
    from baton import quota_worker
    cw = cursor_worker
    _cursor_snapshot(cw, probed_ago=60)
    assert quota_worker.run(cw.config)[0]['state'] == 'fresh'
    assert cw.calls == []
    _cursor_snapshot(cw, probed_ago=11 * 60)
    assert quota_worker.run(cw.config)[0]['state'] == 'fresh'
    assert len(cw.calls) == 1


def test_the_api_probe_interval_defaults_to_ten_minutes(gh):
    from baton import session
    assert session.resolve().config.quota.quota_api_probe_minutes == 10


def test_the_api_interval_applies_to_an_invalid_snapshot(cursor_worker):
    from baton import quota, quota_worker
    cw = cursor_worker
    bad = {"seven_day": "x"}
    _cursor_snapshot(cw, probed_ago=60, windows=bad)
    quota_worker.run(cw.config)
    assert cw.calls == []
    assert quota.reading(str(cw.state), 'cursor', time.time(), 30).status == 'invalid'
    _cursor_snapshot(cw, probed_ago=11 * 60, windows=bad)
    assert quota_worker.run(cw.config)[0]['state'] == 'fresh'
    assert len(cw.calls) == 1
    assert quota.reading(str(cw.state), 'cursor', time.time(), 30).status == 'fresh'
    assert not cw.retry.exists()


def test_api_backoff_survives_a_failed_refresh(cursor_worker, monkeypatch):
    from baton import quota_worker
    cw = cursor_worker
    clock = [time.time()]
    monkeypatch.setattr(quota_worker.time, "time", lambda: clock[0])
    _cursor_snapshot(cw, probed_ago=11 * 60, windows={
        "seven_day": dict(used=.1, resets_at=clock[0] + 10000, observed_at=clock[0] - 11 * 60)})
    cw.outcome["fail"] = True
    assert quota_worker.run(cw.config)[0]['state'] == 'fresh'
    assert len(cw.calls) == 1
    record = json.loads(cw.retry.read_text())
    assert record["failures"] == 1 and record["next_attempt"] > clock[0]
    # The interval has passed again, but the backoff has not.
    clock[0] += 60
    (cw.state / 'quota-cursor.json').write_text(json.dumps({"probed_at": clock[0] - 11 * 60, "windows": {
        "seven_day": dict(used=.1, resets_at=clock[0] + 10000, observed_at=clock[0] - 11 * 60)}}))
    assert record["next_attempt"] > clock[0]
    quota_worker.run(cw.config)
    assert len(cw.calls) == 1 and json.loads(cw.retry.read_text()) == record
    # Past the backoff, a succeeding refresh clears the record.
    clock[0] = record["next_attempt"] + 1
    (cw.state / 'quota-cursor.json').write_text(json.dumps({"probed_at": clock[0] - 11 * 60, "windows": {
        "seven_day": dict(used=.1, resets_at=clock[0] + 10000, observed_at=clock[0] - 11 * 60)}}))
    cw.outcome["fail"] = False
    quota_worker.run(cw.config)
    assert len(cw.calls) == 2
    assert not cw.retry.exists()


def test_a_cursor_run_does_not_call_the_quota_api(gh, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cursor_cli, "refresh_quota", lambda s, now: calls.append(s) or {})
    assert settle.settle(str(tmp_path / "state"), "cursor", "success", 0, "", "t")[0] == 0
    assert calls == []


# ---- a quota cooldown ends when a probe shows quota back (#533) ----

def _rest(cw, until_from_now, vendor='cursor'):
    until = int(cw.now + until_from_now)
    (cw.state / f'{vendor}-cooldown-until').write_text(f'{until}\n')
    return until


def test_an_api_vendor_in_a_quota_cooldown_waits_for_the_cooldown_interval(cursor_worker, tmp_path):
    from baton import quota_worker
    cw = cursor_worker
    until = _rest(cw, 5 * 3600)
    _cursor_snapshot(cw, probed_ago=11 * 60)
    quota_worker.run(cw.config)
    assert cw.calls == [] and (cw.state / 'cursor-cooldown-until').exists()
    _cursor_snapshot(cw, probed_ago=31 * 60)
    quota_worker.run(cw.config)
    assert len(cw.calls) == 1
    assert not (cw.state / 'cursor-cooldown-until').exists()
    assert f"quota: cursor cooldown ended early by probe (was until epoch {until})" in log(tmp_path)


def test_the_cooldown_probe_interval_defaults_to_thirty_minutes(gh):
    from baton import session
    assert session.resolve().config.quota.quota_cooldown_probe_minutes == 30


def test_an_ended_cooldown_makes_the_vendor_available(cursor_worker):
    from baton import quota_worker, vendor_policy
    cw = cursor_worker
    _rest(cw, 5 * 3600)
    _cursor_snapshot(cw, probed_ago=31 * 60)
    assert vendor_policy.availability(str(cw.state), cw.config.quota, 'cursor', cw.now).reason == 'vendor_cooldown'
    quota_worker.run(cw.config)
    assert vendor_policy.availability(str(cw.state), cw.config.quota, 'cursor', time.time()).reason == ''


def test_a_cooldown_stays_when_the_probe_fails(cursor_worker):
    from baton import quota_worker
    cw = cursor_worker
    _rest(cw, 5 * 3600)
    _cursor_snapshot(cw, probed_ago=31 * 60)
    cw.outcome["fail"] = True
    quota_worker.run(cw.config)
    assert len(cw.calls) == 1 and (cw.state / 'cursor-cooldown-until').exists()


def test_a_cooldown_stays_when_the_probe_shows_the_week_over_cap(cursor_worker):
    from baton import quota_worker
    cw = cursor_worker
    cw.outcome["used"] = 0.99
    _rest(cw, 5 * 3600)
    _cursor_snapshot(cw, probed_ago=31 * 60)
    quota_worker.run(cw.config)
    assert len(cw.calls) == 1 and (cw.state / 'cursor-cooldown-until').exists()


def test_a_cooldown_stays_when_a_longer_one_was_written_during_the_probe(cursor_worker, monkeypatch):
    from baton import quota, quota_worker
    cw = cursor_worker
    _rest(cw, 5 * 3600)
    _cursor_snapshot(cw, probed_ago=31 * 60)
    later = int(cw.now + 9 * 3600)

    def refresh(s, at):
        (cw.state / 'cursor-cooldown-until').write_text(f'{later}\n')
        window = {"seven_day": {"used": 0.4, "resets_at": at + 10000}}
        quota.record(s, "cursor", window, at)
        return window
    monkeypatch.setattr(cursor_cli, "refresh_quota", refresh)
    quota_worker.run(cw.config)
    assert (cw.state / 'cursor-cooldown-until').read_text() == f'{later}\n'


def test_an_auth_expired_vendor_in_cooldown_is_probed_every_auth_probe_interval(cursor_worker):
    from baton import quota, quota_worker
    cw = cursor_worker
    quota.credential(str(cw.state), 'cursor', 'auth_expired', cw.now)
    _rest(cw, 5 * 3600)
    for probed_ago_minutes, expected_calls in ((10, 0), (31, 1)):
        _cursor_snapshot(cw, probed_ago=probed_ago_minutes * 60)
        quota_worker.run(cw.config)
        assert len(cw.calls) == expected_calls
        assert (cw.state / 'cursor-cooldown-until').exists()


def test_a_busy_rest_is_not_probed(cursor_worker):
    from dataclasses import replace
    from baton import quota_worker
    cw = cursor_worker
    _rest(cw, 20 * 60)
    _cursor_snapshot(cw, probed_ago=3 * 3600)
    quota_worker.run(cw.config)
    assert cw.calls == [] and (cw.state / 'cursor-cooldown-until').exists()
    # A configured busy rest longer than the default is a busy rest too.
    config = replace(cw.config, models=replace(cw.config.models, busy_minutes=60))
    _rest(cw, 45 * 60)
    quota_worker.run(config)
    assert cw.calls == [] and (cw.state / 'cursor-cooldown-until').exists()


def _codex_cooldown(probe_cli, monkeypatch, *, probed_ago, out=None, fresh=False):
    from baton import quota
    c = _worker_config('codex')
    state, now = c.paths.state, int(time.time())
    state.mkdir(parents=True, exist_ok=True)
    quota.credential(str(state), 'codex', 'authenticated', now)
    observed = now if fresh else now - 7200
    (state / 'quota-codex.json').write_text(json.dumps({
        "probed_at": now - probed_ago, "windows": _good_windows(now, observed)}))
    (state / 'codex-cooldown-until').write_text(f'{now + 5 * 3600}\n')
    if out is None:
        _codex_out(monkeypatch, now)
    else:
        monkeypatch.setenv('FAKE_OUT', json.dumps(out(now)))
    return c, state


def test_a_probe_run_vendor_in_a_quota_cooldown_follows_the_gate_and_the_interval(gh, probe_cli, monkeypatch):
    from baton import quota_worker
    c, state = _codex_cooldown(probe_cli, monkeypatch, probed_ago=31 * 60, fresh=True)
    quota_worker.run(c)
    assert not (probe_cli / 'calls').exists()
    c, state = _codex_cooldown(probe_cli, monkeypatch, probed_ago=10 * 60)
    quota_worker.run(c)
    assert not (probe_cli / 'calls').exists()
    c, state = _codex_cooldown(probe_cli, monkeypatch, probed_ago=31 * 60)
    quota_worker.run(c)
    assert (probe_cli / 'calls').read_text().splitlines() == ['call']
    assert not (state / 'codex-cooldown-until').exists()


def test_a_cooldown_stays_when_the_five_hour_window_is_over_its_limit(gh, probe_cli, monkeypatch):
    from baton import quota_worker
    c, state = _codex_cooldown(probe_cli, monkeypatch, probed_ago=31 * 60, out=lambda now: {'rate_limits': {
        'primary': {'used_percent': 92, 'window_minutes': 300, 'resets_at': now + 10000},
        'secondary': {'used_percent': 20, 'window_minutes': 10080, 'resets_at': now + 10000}}})
    quota_worker.run(c)
    assert (probe_cli / 'calls').exists() and (state / 'codex-cooldown-until').exists()


def test_a_cooldown_stays_when_the_probe_did_not_refresh_every_window(gh, probe_cli, monkeypatch):
    from baton import quota_worker
    c, state = _codex_cooldown(probe_cli, monkeypatch, probed_ago=31 * 60, out=lambda now: {'rate_limits': {
        'primary': {'used_percent': 20, 'window_minutes': 300, 'resets_at': now + 10000}}})
    quota_worker.run(c)
    assert (probe_cli / 'calls').exists() and (state / 'codex-cooldown-until').exists()
