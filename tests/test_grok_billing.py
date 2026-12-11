"""Grok's quota and login come from `grok agent stdio`'s `_x.ai/billing` (#660), against a fake that
answers only the two documented requests."""
import json
from datetime import datetime, timezone

import pytest

from baton import grok_cli, quota
from test_settle import _rest, grok_worker, log  # noqa: F401

REAL_REFRESH = grok_cli.refresh_quota   # before grok_worker replaces it
PERIOD_END = int(datetime(2026, 12, 11, 7, 18, 9, tzinfo=timezone.utc).timestamp())


def _credential(state):
    return json.loads((state / "credential-grok.json").read_text())["result"]


def _window(state):
    return (quota.load(str(state), "grok") or {}).get("windows", {}).get("seven_day")


def test_billing_records_the_weekly_window_and_the_login(grok_worker, fake_billing):
    cw = grok_worker
    fake_billing("ok")
    windows = REAL_REFRESH(str(cw.state), cw.now)
    assert windows == {"seven_day": {"used": 0.94, "resets_at": PERIOD_END}}
    assert _window(cw.state)["used"] == 0.94 and _window(cw.state)["resets_at"] == PERIOD_END
    assert _credential(cw.state) == "authenticated"


def test_billing_marks_the_login_authenticated_during_a_live_auth_cooldown(grok_worker, fake_billing):
    cw = grok_worker
    quota.credential(str(cw.state), "grok", "auth_expired", cw.now)
    _rest(cw, 3600)
    fake_billing("ok")
    REAL_REFRESH(str(cw.state), cw.now + 1)
    assert _credential(cw.state) == "authenticated"


def test_billing_without_a_login_records_auth_expired_and_no_window(grok_worker, fake_billing):
    cw = grok_worker
    fake_billing("logged_out")
    assert REAL_REFRESH(str(cw.state), cw.now) == {}
    assert _credential(cw.state) == "auth_expired" and _window(cw.state) is None


@pytest.mark.parametrize("mode", ["not_found", "missing", "hang"])
@pytest.mark.parametrize("cooling", [False, True])
def test_a_failed_billing_read_fails_the_probe_and_keeps_the_saved_window(
        grok_worker, fake_billing, monkeypatch, tmp_path, mode, cooling):
    cw = grok_worker
    saved = {"seven_day": {"used": 0.5, "resets_at": cw.now + 9999}}
    quota.record(str(cw.state), "grok", saved, cw.now - 600)
    if cooling:
        quota.credential(str(cw.state), "grok", "auth_expired", cw.now)
        _rest(cw, 3600)
    monkeypatch.setattr(grok_cli, "BILLING_TIMEOUT", 2)
    fake_billing(mode)
    with pytest.raises(Exception):
        REAL_REFRESH(str(cw.state), cw.now + 1)
    assert _credential(cw.state) == ("auth_expired" if cooling else "probe_failed")
    assert _window(cw.state)["used"] == 0.5
    assert (cw.state / "grok-cooldown-until").exists() == cooling
    assert any("quota: grok _x.ai/billing failed:" in line for line in log(tmp_path))
