"""An auth cooldown ends when the login works again (#658): the quota worker probes an
auth-expired vendor, and only a login check changes the credential or ends the cooldown."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from baton import grok_cli
# Fixtures and helpers of the #533 cooldown tests, which this builds on.
from test_settle import _grok_snapshot, _rest, _worker_config, grok_worker, log, probe_cli  # noqa: F401

REAL_REFRESH = grok_cli.refresh_quota   # before grok_worker replaces it


def _credential(state, vendor):
    return json.loads((state / f'credential-{vendor}.json').read_text())['result']


def test_the_auth_probe_interval_defaults_to_thirty_minutes(gh):
    from baton import session
    assert session.resolve().config.quota.quota_auth_probe_minutes == 30


def _claude_in_auth_cooldown():
    from baton import quota
    c = _worker_config('claude')
    state, now = c.paths.state, int(time.time())
    state.mkdir(parents=True, exist_ok=True)
    quota.credential(str(state), 'claude', 'auth_expired', now - 3600)
    (state / 'quota-claude.json').write_text(json.dumps({"probed_at": now - 31 * 60, "windows": {}}))
    until = now + 4 * 3600
    (state / 'claude-cooldown-until').write_text(f'{until}\n')
    return c, state, until


def test_a_probe_that_finds_the_login_working_ends_the_auth_cooldown(gh, tmp_path, probe_cli):
    from baton import quota_worker, vendor_policy
    c, state, until = _claude_in_auth_cooldown()
    quota_worker.run(c)
    assert _credential(state, 'claude') == 'authenticated'
    assert not (state / 'claude-cooldown-until').exists()
    assert (f"credential: claude logged in again, auth cooldown ended early (was until epoch {until})"
            in log(tmp_path))
    assert vendor_policy.availability(str(state), c.quota, 'claude', time.time()).reason == ''


@pytest.mark.parametrize("out,rc", [("Failed to authenticate", "0"), ("boom", "1")])
def test_a_probe_that_finds_no_working_login_leaves_the_auth_cooldown(gh, tmp_path, probe_cli, monkeypatch, out, rc):
    from baton import quota_worker, vendor_policy
    c, state, until = _claude_in_auth_cooldown()
    monkeypatch.setenv('FAKE_OUT', out)
    monkeypatch.setenv('FAKE_RC', rc)
    quota_worker.run(c)
    assert (probe_cli / 'calls').exists()
    assert (state / 'claude-cooldown-until').read_text() == f'{until}\n'
    assert _credential(state, 'claude') == 'auth_expired'
    assert vendor_policy.quota_cooldown(str(state), 'claude', c.models.busy_minutes, time.time()) is None
    assert not any('logged in again' in line for line in log(tmp_path))


def _real_grok(cw, monkeypatch, tmp_path, *, status, fetch=None):
    auth = tmp_path / 'auth.json'
    auth.write_text('{"accessToken": "tok"}')
    payload = {"planUsage": {"totalPercentUsed": 10}, "billingCycleEnd": (cw.now + 10000) * 1000}
    fetch = fetch or (lambda token: payload)
    monkeypatch.setattr(grok_cli, 'refresh_quota',
                        lambda state, at: REAL_REFRESH(state, at, auth=auth, fetch=fetch, status=status))


def _grok_auth_cooldown(cw):
    from baton import quota
    quota.credential(str(cw.state), 'grok', 'auth_expired', cw.now)
    until = _rest(cw, 5 * 3600)
    _grok_snapshot(cw, probed_ago=31 * 60)
    return until


def _status(stdout, returncode=0):
    return lambda: SimpleNamespace(returncode=returncode, stdout=stdout)


def test_under_limit_usage_does_not_end_an_auth_cooldown_while_grok_is_logged_out(
        grok_worker, tmp_path, monkeypatch):
    from baton import quota_worker, vendor_policy
    cw = grok_worker
    until = _grok_auth_cooldown(cw)
    _real_grok(cw, monkeypatch, tmp_path, status=_status('{"isAuthenticated": false}'))
    quota_worker.run(cw.config)
    assert (cw.state / 'grok-cooldown-until').read_text() == f'{until}\n'
    assert _credential(cw.state, 'grok') == 'auth_expired'
    assert json.loads((cw.state / 'quota-grok.json').read_text())['windows']['seven_day']['used'] == 0.1
    assert not any('ended early' in line for line in log(tmp_path))
    assert vendor_policy.quota_cooldown(str(cw.state), 'grok', cw.config.models.busy_minutes, time.time()) is None


def test_a_grok_login_check_that_succeeds_ends_the_auth_cooldown(grok_worker, tmp_path, monkeypatch):
    from baton import quota_worker, vendor_policy
    cw = grok_worker
    until = _grok_auth_cooldown(cw)
    _real_grok(cw, monkeypatch, tmp_path, status=_status('{"isAuthenticated": true}'))
    quota_worker.run(cw.config)
    assert not (cw.state / 'grok-cooldown-until').exists()
    assert f"credential: grok logged in again, auth cooldown ended early (was until epoch {until})" in log(tmp_path)
    assert vendor_policy.availability(str(cw.state), cw.config.quota, 'grok', time.time()).reason == ''


def test_the_auth_cooldown_stays_when_its_epoch_changed_during_the_probe(grok_worker, tmp_path, monkeypatch):
    from baton import quota_worker
    cw = grok_worker
    _grok_auth_cooldown(cw)
    payload = {"planUsage": {"totalPercentUsed": 10}, "billingCycleEnd": (cw.now + 10000) * 1000}
    later = cw.now + 9 * 3600

    def fetch(token):
        (cw.state / 'grok-cooldown-until').write_text(f'{later}\n')
        return payload
    _real_grok(cw, monkeypatch, tmp_path, status=_status('{"isAuthenticated": true}'), fetch=fetch)
    quota_worker.run(cw.config)
    assert (cw.state / 'grok-cooldown-until').read_text() == f'{later}\n'


def test_a_failed_probe_does_not_replace_auth_expired_during_a_live_auth_cooldown(tmp_path):
    from baton import quota
    state = str(tmp_path)
    now = time.time()
    quota.credential(state, 'codex', 'auth_expired', now - 100)
    (tmp_path / 'codex-cooldown-until').write_text(f'{int(now) + 3600}\n')
    quota.credential(state, 'codex', 'probe_failed', now)
    assert json.loads((tmp_path / 'credential-codex.json').read_text()) == {
        "result": "auth_expired", "observed_at": now - 100}
    quota.credential(state, 'codex', 'authenticated', now)
    assert _credential(tmp_path, 'codex') == 'authenticated'
    (tmp_path / 'codex-cooldown-until').unlink()
    quota.credential(state, 'codex', 'auth_expired', now + 1)
    quota.credential(state, 'codex', 'probe_failed', now + 2)
    assert _credential(tmp_path, 'codex') == 'probe_failed'


def _grok_refresh(tmp_path, status, *, cooldown=True, fetch=None):
    from baton import quota
    now = time.time()
    quota.credential(str(tmp_path), 'grok', 'auth_expired', now - 3600)
    if cooldown:
        (tmp_path / 'grok-cooldown-until').write_text(f'{int(now) + 3600}\n')
    auth = tmp_path / 'auth.json'
    auth.write_text('{"accessToken": "tok"}')
    payload = {"planUsage": {"totalPercentUsed": 10}, "billingCycleEnd": (int(now) + 10000) * 1000}
    try:
        windows = REAL_REFRESH(str(tmp_path), now, auth=auth, fetch=fetch or (lambda token: payload), status=status)
    except grok_cli.LoginUnreadable:
        windows = None
    return windows, _credential(tmp_path, 'grok')


def _raising(error):
    def status():
        raise error
    return status


@pytest.mark.parametrize("status,expected", [
    (_status('{"isAuthenticated": true}'), 'authenticated'),
    (_status('{"isAuthenticated": false}'), 'auth_expired'),
    (_status('Not logged in'), 'auth_expired'),
    (_status('{"isAuthenticated": true}', returncode=1), 'auth_expired'),
    (_raising(OSError('no cursor-agent')), 'auth_expired'),
    (_raising(subprocess.TimeoutExpired('cursor-agent', 30)), 'auth_expired'),
])
def test_grok_refresh_in_an_auth_cooldown_takes_the_login_only_from_the_status_check(tmp_path, status, expected):
    windows, credential = _grok_refresh(tmp_path, status)
    assert windows and credential == expected


@pytest.mark.parametrize("fetch", [lambda token: {},
                                   lambda token: (_ for _ in ()).throw(grok_cli.LoginUnreadable("x"))])
def test_grok_usage_without_windows_or_login_leaves_auth_expired_in_a_cooldown(tmp_path, fetch):
    assert _grok_refresh(tmp_path, _status('{"isAuthenticated": false}'), fetch=fetch)[1] == 'auth_expired'


def _secret_store_auth(directory):
    auth = directory / 'secret-store-auth.json'
    auth.write_text('{"storedIn": "os-secret-store"}')
    return auth


@pytest.mark.parametrize("status,expected", [(_status('{"isAuthenticated": false}'), 'auth_expired'),
                                              (_status('{"isAuthenticated": true}'), 'authenticated')])
def test_an_unreadable_token_in_an_auth_cooldown_leaves_the_login_the_status_check_wrote(tmp_path, status, expected):
    from baton import quota
    now = time.time()
    quota.credential(str(tmp_path), 'grok', 'auth_expired', now - 3600)
    (tmp_path / 'grok-cooldown-until').write_text(f'{int(now) + 3600}\n')
    with pytest.raises(grok_cli.LoginUnreadable):
        REAL_REFRESH(str(tmp_path), now, auth=_secret_store_auth(tmp_path), status=status,
                     lookup=lambda: None, fetch=lambda token: {})
    assert _credential(tmp_path, 'grok') == expected


def test_a_grok_worker_run_with_a_working_login_but_unreadable_token_ends_the_auth_cooldown(
        grok_worker, tmp_path, monkeypatch):
    from baton import quota_worker
    cw = grok_worker
    _grok_auth_cooldown(cw)
    auth = tmp_path / 'auth.json'
    auth.write_text('{"storedIn": "os-secret-store"}')
    monkeypatch.setattr(grok_cli, 'refresh_quota', lambda state, at: REAL_REFRESH(
        state, at, auth=auth, lookup=lambda: None, status=_status('{"isAuthenticated": true}')))
    quota_worker.run(cw.config)
    assert not (cw.state / 'grok-cooldown-until').exists()
    assert _credential(cw.state, 'grok') == 'authenticated'


def test_grok_refresh_outside_a_cooldown_does_not_run_the_status_check(tmp_path):
    windows, credential = _grok_refresh(tmp_path, _raising(AssertionError('status ran')), cooldown=False)
    assert windows and credential == 'authenticated'
