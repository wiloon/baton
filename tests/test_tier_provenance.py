"""Tier provenance (#747): the run record of a dispatch names the tier source, the profile's advised and
floored tiers, the tier requested and the `[models]` route that answered. These go through
dispatch.dispatch with a stub CLI, the real Hooks and the real ledger (bin/telemetry.py)."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from baton import config, dispatch, tiers
from conftest import without_tier_tables
from test_agents import CODEX_STREAM, claude_stream
from test_closing_check import check, ctx, env  # noqa: F401  (fixtures)
from test_dispatch import LIGHT_DEV, REAL_SETTINGS, runner, tiered  # noqa: F401  (runner is a fixture)

REAL_BIN = str(Path(dispatch.__file__).resolve().parents[1] / "bin")
PROFILE = {"advised": "light", "tier": "light"}
EXAMPLE = Path(dispatch.__file__).resolve().parents[1] / "config.example.toml"
PROVENANCE = ("tier_source", "tier_advised", "tier_floored", "tier", "route")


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
    return {key: record[key] for key in (*PROVENANCE, "requested_model") if key in record}


def provenance(record):
    return {key: record[key] for key in PROVENANCE if key in record}


def mode_of(sess, mode):
    sess.config = replace(sess.config, models=replace(sess.config.models, tier_mode=mode))
    return sess


@pytest.mark.parametrize("mode, tier, route", [("live", "light", "dev_light"), ("observe", "standard", "dev")])
def test_a_profile_driven_step_records_its_advised_floored_tier_and_route(ledger, mode, tier, route):
    sess = mode_of(tiered(ledger, LIGHT_DEV), mode)
    tiers.write(sess, "142", {"dev": PROFILE})
    assert provenance(recorded(ledger, sess)) == {"tier_source": "profile", "tier_advised": "light",
                                                  "tier_floored": "light", "tier": tier, "route": route}


def test_a_flooring_shows_in_the_floored_value_and_not_the_advised_one(ledger):
    sess = tiered(ledger, "")
    tiers.write(sess, "142", {"dev": {"advised": "light", "tier": "standard"}})
    assert provenance(recorded(ledger, sess)) == {"tier_source": "profile", "tier_advised": "light",
                                                  "tier_floored": "standard", "tier": "standard", "route": "dev"}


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
    got = recorded(ledger, sess, "review", review_model="haiku")
    assert (got["route"], got["requested_model"]) == ("review", "haiku")
    assert recorded(ledger, sess, "review")["requested_model"] != "haiku"


@pytest.mark.parametrize("mode, tier", [("live", "light"), ("observe", "standard")])
def test_a_review_reports_its_profile_tier(ledger, mode, tier):
    sess = mode_of(tiered(ledger, ""), mode)
    tiers.write(sess, "142", {"review": {"advised": "light", "tier": "light"}})
    assert provenance(recorded(ledger, sess, "review")) == {
        "tier_source": "profile", "tier_advised": "light", "tier_floored": "light", "tier": tier, "route": "review"}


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
    assert (got["tier_source"], got["tier"]) == (source, tier)
    assert "tier_advised" not in got and "tier_floored" not in got


def test_a_legacy_scalar_in_observe_still_requests_standard(ledger):
    sess = mode_of(tiered(ledger, LIGHT_DEV), "observe")
    tiers.write(sess, "142", {"dev": "light"})
    got = recorded(ledger, sess)
    assert (got["tier_source"], got["tier"], got["route"]) == ("profile", "standard", "dev")


def test_a_code_override_is_recorded_with_empty_profile_fields(ledger):
    sess = tiered(ledger, "")
    tiers.write(sess, "142", {"spec_review": {"advised": "heavy", "tier": "heavy"}})
    got = recorded(ledger, sess, "spec_review", tiers={"spec_review": "light"})
    assert provenance(got) == {"tier_source": "override", "tier": "light", "route": got["route"]}


def test_configure_returns_the_first_four_fields_of_the_plan(runner):
    sess = tiered(runner, LIGHT_DEV)
    tiers.write(sess, "142", {"dev": PROFILE})
    planned = dispatch.plan("claude", "dev", sess)
    assert dispatch.configure("claude", "dev", sess) == tuple(planned[:4])
    assert (planned.choice, planned.route) == (tiers.Choice("profile", "light", "light", "light"), "dev_light")


def loads(tmp_path, table):
    path = tmp_path / "routes.toml"
    text = without_tier_tables(EXAMPLE.read_text())
    if f"[models.routes.{table}]" not in text:   # a table the baseline already has is accepted by the baseline
        text += f'\n[models.routes.{table}]\nclaude = {{ model = "claude_probe" }}\n'
    path.write_text(text)
    try:
        config.load(path, home=tmp_path / "home")
    except config.ConfigError:
        return False
    return True


def test_the_route_keys_are_the_tables_the_loader_accepts(tmp_path):
    candidates = {f"{r}{s}" for r in config.ROUTE_ROLES for s in ("", "_followup", "_light", "_heavy")}
    accepted = {name for name in candidates if loads(tmp_path, name)}
    assert accepted == config.ROUTE_KEYS & candidates
    assert {"scan_light", "scan_heavy", "screenshot_review_light", "screenshot_review_followup"}.isdisjoint(accepted)
    assert {"dev", "dev_light", "dev_followup", "fix_followup"} <= accepted


REAL_DISPATCH = dispatch.dispatch


@pytest.mark.parametrize("mode", ["live", "observe"])
def test_the_closing_check_records_its_light_override_despite_a_conflicting_saved_profile(ledger, check, monkeypatch,
                                                                                          mode):
    """closing_check.run, through the real dispatch and Hooks with a stub CLI."""
    sess = mode_of(tiered(ledger, '\n[models.routes.spec_review_light]\ncodex = { model = "codex_fast" }\n'), mode)
    tiers.write(sess, "7", {"spec_review": {"advised": "heavy", "tier": "heavy"}})
    ledger.plan(stream=CODEX_STREAM)

    def through(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kw):
        return REAL_DISPATCH(vendor, role, prompt, tag, str(ledger.worktree), settings=REAL_SETTINGS,
                             env=sess.with_runtime(issue=env.runtime.issue, tiers=env.runtime.tiers))
    monkeypatch.setattr(dispatch, "dispatch", through)
    assert check.run() == 80
    [path] = (ledger.state_dir / "telemetry" / "runs").glob("*.json")
    row = json.loads(path.read_text())
    assert row["role"] == "spec_review" and row["tier_source"] == "override" and row["tier"] == "light"
    assert row["route"] == "spec_review_light"
    assert "tier_advised" not in row and "tier_floored" not in row
