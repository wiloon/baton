"""Tier provenance (#747): the run record of a dispatch names the tier source, the profile's advised and
floored tiers, the tier requested and the `[models]` route that answered. These go through
dispatch.dispatch with a stub CLI, the real Hooks and the real ledger (bin/telemetry.py)."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from baton import config, dispatch, tiers
from test_agents import claude_stream
from test_dispatch import LIGHT_DEV, REAL_SETTINGS, runner, tiered  # noqa: F401  (runner is a fixture)

REAL_BIN = str(Path(dispatch.__file__).resolve().parents[1] / "bin")
PROFILE = {"advised": "light", "tier": "light"}


@pytest.fixture
def ledger(runner, monkeypatch):
    """`runner` whose telemetry is the real bin/telemetry.py, writing run records under its state dir."""
    monkeypatch.setitem(runner.env, "SELF_DIR", REAL_BIN)
    runner.enable_telemetry = lambda: (runner.state_dir / "telemetry-enabled").touch()
    runner.enable_telemetry()
    return runner


def recorded(runner, sess, role="dev", **runtime):
    """The run record the dispatch of ROLE wrote."""
    runner.plan(stream=claude_stream("ok"))
    dispatch.dispatch("claude", role, "p", "t", str(runner.worktree), settings=REAL_SETTINGS,
                      env=sess.with_runtime(**runtime) if runtime else sess)
    [path] = (runner.state_dir / "telemetry" / "runs").glob("*.json")
    record = json.loads(path.read_text())
    path.unlink()
    return {key: record.get(key, "") for key in ("tier_source", "tier_advised", "tier_floored", "tier", "route")}


def mode_of(sess, mode):
    sess.config = replace(sess.config, models=replace(sess.config.models, tier_mode=mode))
    return sess


@pytest.mark.parametrize("mode, tier, route", [("live", "light", "dev_light"), ("observe", "standard", "dev")])
def test_a_profile_driven_step_records_its_advised_floored_tier_and_route(ledger, mode, tier, route):
    sess = mode_of(tiered(ledger, LIGHT_DEV), mode)
    tiers.write(sess, "142", {"dev": PROFILE})
    assert recorded(ledger, sess) == {"tier_source": "profile", "tier_advised": "light", "tier_floored": "light",
                                      "tier": tier, "route": route}


def test_a_flooring_shows_in_the_floored_value_and_not_the_advised_one(ledger):
    sess = tiered(ledger, "")
    tiers.write(sess, "142", {"dev": {"advised": "light", "tier": "standard"}})
    assert recorded(ledger, sess) == {"tier_source": "profile", "tier_advised": "light", "tier_floored": "standard",
                                      "tier": "standard", "route": "dev"}


def test_an_inherited_light_entry_reports_the_base_route(ledger):
    sess = tiered(ledger, "")   # no dev_light table: the light request inherits the dev entry
    tiers.write(sess, "142", {"dev": PROFILE})
    got = recorded(ledger, sess)
    assert (got["route"], got["tier"]) == ("dev", "light")


def test_a_follow_up_run_reports_its_follow_up_entry_or_the_base_one_when_missing(ledger):
    sess = tiered(ledger, '\n[models.routes.fix_followup]\nclaude = { model = "claude_probe" }\n')
    tiers.write(sess, "142", {"fix": {"advised": "heavy", "tier": "heavy"}})
    assert recorded(ledger, sess, "fix", fix_followup=True)["route"] == "fix_followup"
    trimmed = replace(sess.config.models, routes=tuple(r for r in sess.config.models.routes if r[0] != "fix_followup"))
    sess.config = replace(sess.config, models=trimmed)
    followed = recorded(ledger, sess, "fix", fix_followup=True)
    assert (followed["route"], followed["tier"]) == ("fix", "heavy")


def test_a_replaced_review_model_keeps_the_route_it_was_resolved_from(ledger):
    sess = tiered(ledger, "")
    assert recorded(ledger, sess, "review", review_model="haiku")["route"] == "review"


@pytest.mark.parametrize("mode", ["live", "observe"])
def test_a_held_review_reports_no_source_and_standard(ledger, mode):
    sess = mode_of(tiered(ledger, ""), mode)
    tiers.write(sess, "142", {"review": {"advised": "light", "tier": "light"}})
    assert recorded(ledger, sess, "review") == {"tier_source": "none", "tier_advised": "", "tier_floored": "",
                                                "tier": "standard", "route": "review"}


@pytest.mark.parametrize("record, source, tier", [
    (None, "none", "standard"),
    ("{", "none", "standard"),
    (json.dumps({"dev": "huge"}), "none", "standard"),
    (json.dumps({"dev": "light"}), "profile", "light"),   # a legacy scalar: it routes, with no advised tier
])
def test_a_missing_unreadable_or_legacy_record(ledger, record, source, tier):
    sess = mode_of(tiered(ledger, LIGHT_DEV), "live")
    if record is not None:
        tiers.path(sess, "142").write_text(record)
    got = recorded(ledger, sess)
    assert (got["tier_source"], got["tier"], got["tier_advised"], got["tier_floored"]) == (source, tier, "", "")


def test_a_legacy_scalar_in_observe_still_requests_standard(ledger):
    sess = mode_of(tiered(ledger, LIGHT_DEV), "observe")
    tiers.write(sess, "142", {"dev": "light"})
    got = recorded(ledger, sess)
    assert (got["tier_source"], got["tier"], got["route"]) == ("profile", "standard", "dev")


def test_a_code_override_is_recorded_with_empty_profile_fields(ledger):
    sess = tiered(ledger, "")
    tiers.write(sess, "142", {"spec_review": {"advised": "heavy", "tier": "heavy"}})
    got = recorded(ledger, sess, "spec_review", tiers={"spec_review": "light"})
    assert (got["tier_source"], got["tier"], got["tier_advised"], got["tier_floored"]) == ("override", "light", "", "")


def test_configure_returns_the_first_four_fields_of_the_plan(runner):
    sess = tiered(runner, LIGHT_DEV)
    tiers.write(sess, "142", {"dev": PROFILE})
    planned = dispatch.plan("claude", "dev", sess)
    assert dispatch.configure("claude", "dev", sess) == tuple(planned[:4])
    assert (planned.choice, planned.route) == (tiers.Choice("profile", "light", "light", "light"), "dev_light")


def test_the_route_keys_are_the_tables_the_loader_accepts():
    assert config.ROUTE_KEYS == {*config.ROUTE_ROLES,
                                 *(f"{r}_followup" for r in config.ROUTE_ROLES if r != "screenshot_review"),
                                 *(f"{r}_{t}" for r in config.TIERED_ROUTES for t in ("light", "heavy"))}
    assert {"scan_light", "scan_heavy", "screenshot_review_light", "screenshot_review_followup"}.isdisjoint(config.ROUTE_KEYS)
