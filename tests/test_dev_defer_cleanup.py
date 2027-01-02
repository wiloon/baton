"""First dev run stopped by quota, busy or login: keep commits, back up and reset uncommitted edits,
retire the first-run journal, and hand off on cleanup or pre-run probe failure (#1238)."""

from dataclasses import replace
import json
from pathlib import Path
import time

import pytest

from baton import agents, config, dev, dispatch, maintenance, recovery, recovery_step, restart, session, tick
from conftest import full_text, sh, with_loaded_vendors
from test_agents import lines
from test_agy import agy_runner, install_fake_agy, with_agy  # noqa: F401  (fixture)
from test_tick import (  # noqa: F401  (fixtures)
    DONE, _reasons, _watch_handoffs, advised_dev, body_of, ctx, devrun, env, implements,
)

REAL_PICK = tick.Tick.pick_vendor
QUOTA_RESULT_STREAM = lines({"event": "result", "result": {
    "status": "FAILED", "error": "RESOURCE_EXHAUSTED: quota exceeded", "response": "",
}})
STOP_FORMATS = (
    pytest.param({"rc": 1, "stderr": "RESOURCE_EXHAUSTED: quota exceeded\n"}, id="exit-nonzero"),
    pytest.param({"rc": 0, "stream": QUOTA_RESULT_STREAM}, id="error-result-exit-0"),
)


def _backup_refs(wt):
    out = sh(wt, "git", "for-each-ref", "--format=%(refname)", "refs/baton/backup/")
    return [line for line in out.splitlines() if line]


def _make_agy_dev(devrun, tmp_path, monkeypatch, *, dev_vendors=("agy", "claude")):
    """Real dispatch.dispatch + fake `agy` CLI + real Tick.pick_vendor on devrun's worktree."""
    fake, home = tmp_path / "fake-agy", Path(devrun.env["HOME"])
    install_fake_agy(fake, home, monkeypatch)

    cfg_text = with_agy(full_text()).replace('quota = "extra"\ncap = 0.9', 'quota = "pool"\ncap = 0.9')
    cfg_path = Path(devrun.env["CTX"], "agy-dev.toml")
    cfg_path.write_text(cfg_text)
    loaded = config.load(cfg_path, home=home)
    vendors_cfg = tuple(
        replace(vcfg, roles=tuple(r for r in vcfg.roles if r != "dev") + (("dev",) if vcfg.id in dev_vendors else ()))
        for vcfg in loaded.vendors
    )

    real_make, real_resolve = devrun.make, session.resolve

    def make(*argv, **extra):
        t = real_make(*argv, **extra)
        cfg = with_loaded_vendors(t.env.config, loaded, vendors=vendors_cfg)
        t.env = replace(t.env, config=cfg)
        monkeypatch.setattr(session, "resolve", lambda value=None: t.env if value is None else real_resolve(value))
        return t

    devrun.make = make
    devrun.go = lambda **extra: (lambda t: (t, t.item(lambda: dev.run(t, devrun.issue))))(devrun.make(**extra))
    monkeypatch.setattr(dev.dispatch, "dispatch", devrun.real_dispatch)
    monkeypatch.setattr(tick.Tick, "pick_vendor", REAL_PICK)

    devrun.fake_dir = fake
    devrun.plan_agy = lambda **plan: (fake / "plan.json").write_text(json.dumps(plan))
    devrun.agy_calls = lambda: (fake / "calls").read_text().split() if (fake / "calls").exists() else []
    devrun.wt = Path(devrun.env["WT_ROOT"], f"agent-{devrun.issue}")
    devrun.record = devrun.path(f"dev-interrupted-{devrun.issue}.json")
    return devrun


def _run_cleanup_failure(devrun, tmp_path, monkeypatch, stop_plan, inject):
    """Run one first-dev quota tick after INJECT(h, monkeypatch) installs a fault; return (h, rc, seen, launched)."""
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy", "claude"))
    h.path("claude-cooldown-until").write_text(str(int(time.time()) + 3600))
    seen, launched = _watch_handoffs(monkeypatch), []
    real_disp = dev.dispatch.dispatch

    def spy_disp(vendor, *args, **kw):
        launched.append(vendor)
        return real_disp(vendor, *args, **kw)

    monkeypatch.setattr(dev.dispatch, "dispatch", spy_disp)
    h.plan_agy(commit=True, write_files=["untracked.txt"], **stop_plan)
    inject(h, monkeypatch)
    _, rc = h.go()
    return h, rc, seen, launched


def _inject_step_raw(fault):
    def inject(h, monkeypatch):
        real_raw = recovery_step.Step.raw
        monkeypatch.setattr(recovery_step.Step, "raw", lambda self, cwd, *a, **e: fault(real_raw, self, cwd, *a, **e))
    return inject


def _assert_deferred_clean(h, rc, seen, *, backups):
    """Assert a deferred first dev run kept its commit, cleaned the tree, and retired the journal."""
    assert rc == 75, h.log()
    assert _reasons(seen) == []
    assert (h.wt / "committed.txt").read_text() == "x\n"
    assert not (h.wt / "untracked.txt").exists()
    assert sh(h.wt, "git", "status", "--porcelain") == ""
    refs = _backup_refs(h.wt)
    assert len(refs) == backups
    assert not h.record.exists()
    return refs


def _spy_tick2(h, monkeypatch, claude_run):
    """Spy on tick 2's pick_vendor and dispatch; run CLAUDE_RUN when claude is dispatched."""
    picks, launches = [], []
    real_pick, real_disp = tick.Tick.pick_vendor, dev.dispatch.dispatch

    def spy_pick(self, role, mode, cands, **kw):
        picks.append({"ineligible": kw.get("ineligible", ()), "record_exists": h.record.exists()})
        return real_pick(self, role, mode, cands, **kw)

    def spy_disp(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kw):
        launches.append({"vendor": vendor, "recovery": kw.get("recovery", ""), "record_exists": h.record.exists()})
        if vendor == "claude":
            assert (Path(cwd) / "committed.txt").read_text() == "x\n"
            assert sh(cwd, "git", "status", "--porcelain") == ""
            return claude_run(cwd, output)
        return real_disp(vendor, role, prompt, tag, cwd, settings, output, env, hooks, **kw)

    monkeypatch.setattr(tick.Tick, "pick_vendor", spy_pick)
    monkeypatch.setattr(dev.dispatch, "dispatch", spy_disp)
    return picks, launches


@pytest.mark.parametrize("stop_plan", STOP_FORMATS)
def test_first_dev_run_quota_keeps_commit_saves_backup_and_retires_journal_for_next_tick(
    devrun, tmp_path, monkeypatch, stop_plan
):
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy", "claude"))
    # Force agy on tick 1 via real pick_vendor by cooling claude down only for tick 1, then clearing claude cooldown.
    claude_cd = h.path("claude-cooldown-until")
    claude_cd.write_text(str(int(time.time()) + 3600))
    seen = _watch_handoffs(monkeypatch)
    h.plan_agy(commit=True, write_files=["untracked.txt"], **stop_plan)

    _, rc = h.go()

    refs = _assert_deferred_clean(h, rc, seen, backups=1)
    assert h.agy_calls() == ["agy"], h.log()
    assert refs[0].startswith("refs/baton/backup/issue-300/")
    assert sh(h.wt, "git", "show", f"{refs[0]}:untracked.txt") == "from denied run"
    patches = list(Path(h.env["LOGS"]).glob("*.uncommitted.patch"))
    assert len(patches) == 1 and "untracked.txt" in patches[0].read_text()

    # Tick 2: claude is now eligible, agy is in cooldown; journal is gone before launch, no redo, no exclusion.
    claude_cd.unlink()
    picks, launches = _spy_tick2(h, monkeypatch, implements(commit=True))
    _, rc2 = h.go()

    assert rc2 == 80
    assert picks == [{"ineligible": (), "record_exists": False}]
    assert launches == [{"vendor": "claude", "recovery": "", "record_exists": True}]
    # Verify the first-run journal was gone before tick 2 opened its own launch entry:
    # open_launch writes the launch entry right before dispatch; confirm no prior entry existed in it.
    assert not h.record.exists()
    assert h.gh.ran("pr", "create")


@pytest.mark.parametrize("tick2_fails", [False, True], ids=["alternate-succeeds", "alternate-fails-keeps-budget"])
def test_granted_retry_defer_after_commit_restores_normal_selection_and_keeps_budget(
    advised_dev, tmp_path, monkeypatch, tick2_fails
):
    """A first dev run under an advisor retry grant commits and defers on quota: settle() saves the
    grant as progressed, and tick 2 still uses normal vendor selection while preserving the grant's
    single-retry budget and retained commits."""
    advised_dev.action = "retry_step"
    h = _make_agy_dev(advised_dev, tmp_path, monkeypatch, dev_vendors=("agy", "claude"))
    claude_cd = h.path("claude-cooldown-until")
    claude_cd.write_text(str(int(time.time()) + 3600))
    seen = _watch_handoffs(monkeypatch)

    # Tick 1: agy fails once -> advisor grants retry_step for agy -> granted dispatch commits and hits quota.
    real_disp = dev.dispatch.dispatch
    first_call = [True]

    def tick1_disp(vendor, *args, **kw):
        if first_call[0]:
            first_call[0] = False
            return {**DONE, "outcome": "RESULT: failed boom", "reply": "first attempt failed"}
        return real_disp(vendor, *args, **kw)

    monkeypatch.setattr(dev.dispatch, "dispatch", tick1_disp)
    h.plan_agy(commit=True, write_files=["untracked.txt"], rc=0, stream=QUOTA_RESULT_STREAM)

    _, rc = h.go()

    _assert_deferred_clean(h, rc, seen, backups=1)
    assert len(advised_dev.advice_calls) == 1
    saved = recovery.load(h.make().env, h.issue, h.issue)
    assert saved is not None and saved["state"] == "progressed"

    # Tick 2: agy is in cooldown, claude is eligible -> normal selection picks claude (no redo, no exclusion).
    claude_cd.unlink()
    monkeypatch.setattr(dev.dispatch, "dispatch", real_disp)
    claude_run = (
        (lambda cwd, out: {**DONE, "outcome": "RESULT: failed again", "reply": "second failure"})
        if tick2_fails else implements(commit=True)
    )
    picks, launches = _spy_tick2(h, monkeypatch, claude_run)
    _, rc2 = h.go()

    assert rc2 == 80
    assert picks == [{"ineligible": (), "record_exists": False}]
    assert launches == [{"vendor": "claude", "recovery": "", "record_exists": True}]
    assert recovery.load(h.make().env, h.issue, h.issue) is None
    if tick2_fails:
        # Retry budget preserved: tick 2 handed off directly without offering another retry.
        assert [actions for _, actions in advised_dev.advice_calls[1:]] == [("handoff",)]
        assert _reasons(seen) == ["dev_run_failed"]
        assert not h.gh.ran("pr", "create")
    else:
        assert len(advised_dev.advice_calls) == 1
        assert _reasons(seen) == []
        assert h.gh.ran("pr", "create")


@pytest.mark.parametrize("stop_plan", [
    pytest.param({"rc": 1, "stderr": "model is overloaded / at capacity\n"}, id="busy"),
    pytest.param({"rc": 1, "stderr": "authentication failed: please sign in\n"}, id="login"),
])
def test_first_dev_run_busy_or_login_cleans_up_and_waits_when_no_other_dev_vendor_can_run(
    devrun, tmp_path, monkeypatch, stop_plan
):
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy",))
    seen = _watch_handoffs(monkeypatch)
    h.plan_agy(commit=True, write_files=["untracked.txt"], **stop_plan)

    _, rc = h.go()
    _assert_deferred_clean(h, rc, seen, backups=1)

    # Next tick: only agy is granted dev and it is in cooldown -> issue keeps waiting (ADR 0061), no handoff.
    _, rc2 = h.go()
    assert rc2 == 75
    assert _reasons(seen) == []
    assert h.agy_calls() == ["agy"], h.log()


def test_first_dev_run_quota_on_clean_worktree_makes_no_backup(devrun, tmp_path, monkeypatch):
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy",))
    seen = _watch_handoffs(monkeypatch)
    h.plan_agy(commit=True, rc=0, stream=QUOTA_RESULT_STREAM)

    _, rc = h.go()

    _assert_deferred_clean(h, rc, seen, backups=0)
    assert list(Path(h.env["LOGS"]).glob("*.uncommitted.patch")) == []


@pytest.mark.parametrize("reason", ["cooldown", "maintenance", "credentials"])
def test_pre_launch_deferral_only_closes_launch_entry(devrun, tmp_path, monkeypatch, reason):
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy",))
    seen = _watch_handoffs(monkeypatch)
    discarded = []
    monkeypatch.setattr(dev, "discard_run", lambda *a, **k: discarded.append(a))
    # Force pick_vendor to return agy so the deferral happens inside dispatch before launch.
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, mode, cands, **k: "agy")
    if reason == "cooldown":
        h.path("agy-cooldown-until").write_text(str(int(time.time()) + 3600))
    elif reason == "maintenance":
        # Defer inside dispatch.admit (after dev.run's own tick.draining() check).
        real_admit = maintenance.admit
        calls = [0]
        def admit_once(state, lock_path, **kw):
            calls[0] += 1
            if lock_path is None:
                return maintenance.Admission(reason="draining", lock=None)
            return real_admit(state, lock_path, **kw)
        monkeypatch.setattr(maintenance, "admit", admit_once)
    elif reason == "credentials":
        monkeypatch.setattr(agents, "preflight", lambda vendor, settings=None: "RESULT: failed login required")

    _, rc = h.go()

    assert rc == 75, h.log()
    assert _reasons(seen) == []
    assert discarded == []
    assert h.agy_calls() == []
    assert not h.record.exists()


@pytest.mark.parametrize("stop_plan", STOP_FORMATS)
def test_failed_pre_run_git_probe_stays_terminal_restore_failure(devrun, tmp_path, monkeypatch, stop_plan):
    h = _make_agy_dev(devrun, tmp_path, monkeypatch, dev_vendors=("agy", "claude"))
    claude_cd = h.path("claude-cooldown-until")
    claude_cd.write_text(str(int(time.time()) + 3600))
    seen = _watch_handoffs(monkeypatch)
    discarded = []
    monkeypatch.setattr(dev, "discard_run", lambda *a, **k: discarded.append(a))
    h.plan_agy(commit=True, write_files=["untracked.txt"], **stop_plan)

    real_read_state = dispatch.read_state
    monkeypatch.setattr(dispatch, "read_state", lambda cwd: {"failed": "git rev-parse --git-path MERGE_HEAD: failed"})

    # Run through tick.item so RestoreFailed is handled as a terminal handoff like production.
    t = h.make()
    rc = t.item(lambda: dev.run(t, h.issue))

    assert rc == 1
    assert _reasons(seen) == ["run_restore_failed"]
    assert discarded == []
    assert _backup_refs(h.wt) == []
    assert not h.record.exists()
    assert h.agy_calls() == ["agy"], h.log()
    monkeypatch.setattr(dispatch, "read_state", real_read_state)


def test_failed_backup_hands_off_and_launches_no_further_worker(devrun, tmp_path, monkeypatch):
    def fail_update_ref(real, self, cwd, *args, **env):
        if args and args[0] == "update-ref":
            raise restart.Failed("git update-ref: simulated backup failure")
        return real(self, cwd, *args, **env)

    h, rc, seen, launched = _run_cleanup_failure(
        devrun, tmp_path, monkeypatch, {"rc": 0, "stream": QUOTA_RESULT_STREAM}, _inject_step_raw(fail_update_ref)
    )

    assert rc == 80 and _reasons(seen) == ["dev_run_failed"]
    assert launched == ["agy"] and _backup_refs(h.wt) == []
    notice = seen["notices"][-1][1]
    assert "simulated backup failure" in notice and "refs/baton/backup/" not in notice
    assert not h.record.exists()


def _fail_hard_reset(real, self, cwd, *args, **env):
    if args[:2] == ("reset", "--hard"):
        raise restart.Failed("git reset: simulated reset failure")
    return real(self, cwd, *args, **env)


def _noop_clean(real, self, cwd, *args, **env):
    if args and args[0] == "clean":
        return b""
    return real(self, cwd, *args, **env)


def _fail_finish_write(h, monkeypatch):
    real_write = recovery_step.Step.write

    def write(self, label):
        if label == "finish":
            raise restart.Failed("writing journal: simulated finish write failure")
        return real_write(self, label)

    monkeypatch.setattr(recovery_step.Step, "write", write)


def _fail_retire_unlink(h, monkeypatch):
    real_unlink = Path.unlink

    def unlink(self, *args, **kw):
        if self == h.record:
            raise OSError("simulated retire failure")
        return real_unlink(self, *args, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)


@pytest.mark.parametrize("stop_plan,inject,expected_detail", [
    pytest.param(
        {"rc": 0, "stream": QUOTA_RESULT_STREAM},
        _inject_step_raw(_fail_hard_reset),
        "simulated reset failure",
        id="git-reset-error",
    ),
    pytest.param(
        {"rc": 1, "stderr": "RESOURCE_EXHAUSTED: quota exceeded\n"},
        _inject_step_raw(_noop_clean),
        "still dirty after the reset",
        id="dirty-after-reset",
    ),
    pytest.param(
        {"rc": 0, "stream": QUOTA_RESULT_STREAM},
        _fail_finish_write,
        "simulated finish write failure",
        id="journal-finish-write-error",
    ),
    pytest.param(
        {"rc": 0, "stream": QUOTA_RESULT_STREAM},
        _fail_retire_unlink,
        "simulated retire failure",
        id="journal-retire-error",
    ),
])
def test_post_backup_failure_hands_off_naming_ref_and_log(
    devrun, tmp_path, monkeypatch, stop_plan, inject, expected_detail
):
    h, rc, seen, launched = _run_cleanup_failure(devrun, tmp_path, monkeypatch, stop_plan, inject)

    assert rc == 80 and _reasons(seen) == ["dev_run_failed"]
    assert launched == ["agy"]
    (ref,) = _backup_refs(h.wt)
    (log,) = list(Path(h.env["LOGS"]).glob("*-issue-300-dev*.jsonl"))
    notice = seen["notices"][-1][1]
    assert ref in notice and str(log) in notice and expected_detail in notice


@pytest.mark.parametrize("role,recover_interrupt", [
    ("fix", True),
    ("dev", False),
])
def test_dispatch_skips_reset_only_for_first_dev_defer_handoff(
    agy_runner, role, recover_interrupt
):
    start = agy_runner.head()
    agy_runner.plan(commit=True, write_files=["untracked.txt"], rc=0, stream=QUOTA_RESULT_STREAM)

    out = agy_runner.run(role=role, recover_interrupt=recover_interrupt)

    assert out["rc"] == 75
    assert out["discarded"] is True
    assert not out.get("defer_cleanup")
    assert agy_runner.head() == start
    assert not (agy_runner.worktree / "untracked.txt").exists()
