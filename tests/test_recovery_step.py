"""#487 (ADR 0022, ADR 0023): the fail-stop discard of an interrupted dev run, with a Git backup.

Everything runs through dev.run on the `redo` fixture of test_tick: a real clone, real Git, scripted
adapter outcomes. A fault hook raises inside the discard, once per call index, to stand for a runner
stop at that point; a second tick then has to leave no edit destroyed, launch no agent on a dirty or
unverified tree and hand an unfinished discard off."""
import contextlib
import json
from pathlib import Path

import pytest

from baton import dev, recovery_step, restart, session
from conftest import sh
from test_fresh_start import closed_pr, queue, wt_of
from test_tick import (DONE, _reasons, _watch_handoffs, ctx, devrun, env, implements,  # noqa: F401
                       interrupted_run, issue, label_event, label_history, redo, rest_pr, set_branch_history)

BACKUPS = "refs/baton/backup/issue-300"


class Stopped(RuntimeError):
    """The runner stopped."""


def record_path(redo):
    return Path(redo.env["STATE"], "dev-interrupted-300.json")


def refs(redo):
    out = sh(redo.repo, "git", "for-each-ref", "--format=%(refname)", BACKUPS)
    return out.split("\n") if out else []


def edits(log, rc=1, status="failure", original=None, staged_then_changed=False):
    """A vendor that edits the tree (tracked, untracked, optionally staged-then-changed) and dies."""
    def run(cwd, output):
        files = sh(cwd, "git", "ls-files").split("\n")
        Path(cwd, files[0]).write_text("half-done edit\n")
        Path(cwd, "half.txt").write_text("untracked\n")
        if staged_then_changed:
            Path(cwd, files[0]).write_text("staged version\n")
            sh(cwd, "git", "add", files[0])
            Path(cwd, files[0]).write_text("disk version\n")
        if original is not None:
            original["staged"] = sh(cwd, "git", "write-tree")
            original["full"] = restart.scratch_tree(cwd, lambda c, *a, **e: restart._git(c, *a, **e))
        if Path(log).parent.is_dir():
            Path(log).write_text("{}\n")
        return {**DONE, "rc": rc, "status": status, "outcome": "RESULT: failed rc=1", "reply": "",
                "interrupted": rc == 1, "log": str(log), "defer": "quota" if rc == 75 else ""}
    return run


def quiet(log):
    """A vendor that dies without touching the tree."""
    def run(cwd, output):
        Path(log).write_text("{}\n")
        return {**DONE, "rc": 1, "status": "failure", "outcome": "RESULT: failed rc=1", "reply": "",
                "interrupted": True, "log": str(log), "defer": ""}
    return run


@pytest.fixture
def fault(monkeypatch):
    """Install a hook on the recovery step's entry; returns a recorder with .calls and .at."""
    state = type("Fault", (), {})()
    state.calls, state.at, state.on_label = [], None, {}

    def hook(index, label):
        state.calls.append(label)
        count = len(state.calls)
        if label in state.on_label and state.on_label[label][0] == state.calls.count(label):
            state.on_label[label][1]()
        if state.at == count:
            raise Stopped(f"stopped at call {count} ({label})")

    monkeypatch.setattr(recovery_step, "FAULT", hook)
    return state


def tick_stopped(redo):
    with contextlib.suppress(Stopped):
        return redo.go()
    return None


SCENARIOS = {
    "first": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", **kw)],
    "interrupted-redo": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", **kw),
                                            edits(redo.logs / "second-dev.jsonl")],
    "deferred-redo": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", **kw),
                                         edits(redo.logs / "second-dev.jsonl", rc=75, status="quota")],
}
CALLS = {"first": 25, "interrupted-redo": 50, "deferred-redo": 50}   # of the whole scenario


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_the_number_of_calls_per_discard_matches_what_the_stop_test_covers(redo, fault, monkeypatch, scenario):
    """Every git command of the discard goes through the step's entry: none is run around it."""
    bypassed, window = [], {"open": False, "armed": False}
    real = session.run_process

    def spy(args, *a, **k):
        if window["open"] and args[0] == "git":
            if not window["armed"]:
                bypassed.append(args)
            window["armed"] = False
        return real(args, *a, **k)

    def watch(index, label):
        window["open"] = label != "write finish"
        window["armed"] = label.startswith("git")

    monkeypatch.setattr(session, "run_process", spy)
    previous = recovery_step.FAULT
    monkeypatch.setattr(recovery_step, "FAULT", lambda i, label: (previous(i, label), watch(i, label)))
    redo.script = SCENARIOS[scenario](redo) + [implements()]
    redo.go()
    assert not bypassed, bypassed
    assert len(fault.calls) == CALLS[scenario], f"{len(fault.calls)} calls: update CALLS and the stop range"
    assert fault.calls[0] == "git branch" and "write finish" in fault.calls


@pytest.mark.parametrize("variant", ["plain", "staged-then-changed"])
@pytest.mark.parametrize("scenario, stop", [(name, at) for name in sorted(SCENARIOS) for at in range(1, CALLS[name] + 1)])
def test_a_runner_stop_at_any_call_of_a_discard_loses_nothing_and_never_launches_on_a_dirty_tree(
        redo, fault, monkeypatch, scenario, variant, stop):
    seen = _watch_handoffs(monkeypatch)
    original = {}
    redo.script = SCENARIOS[scenario](redo, original=original, staged_then_changed=variant != "plain")
    fault.at = stop
    tick_stopped(redo)
    fault.at = None
    stopped_mid_step = any(run.get("state") == "in-progress" for run in
                           (json.loads(record_path(redo).read_text()) if record_path(redo).is_file() else []))
    wt = Path(redo.runs[0]["cwd"])
    # (a) the content is unchanged, or a backup holds both versions of it
    unchanged = (sh(wt, "git", "write-tree") == original["staged"]
                 and restart.scratch_tree(wt, restart._git) == original["full"]
                 and (wt / "half.txt").is_file())
    if not unchanged and sh(wt, "git", "status", "--porcelain") == "":
        saved = [ref for ref in refs(redo)
                 if sh(redo.repo, "git", "rev-parse", f"{ref}^{{tree}}") == original["full"]
                 and sh(redo.repo, "git", "rev-parse", f"{ref}~1^{{tree}}") == original["staged"]]
        assert saved, (refs(redo), stop)
    # the next tick: clean launches only, and an unfinished discard hands off
    launches, launched = len(redo.runs), []

    def launch(cwd, output):
        launched.append(sh(cwd, "git", "status", "--porcelain"))
        return implements()(cwd, output)

    redo.script = [launch, launch]
    seen["events"].clear()
    redo.go()
    assert launched in ([], [""]) or set(launched) == {""}, launched          # (c)
    if stopped_mid_step:                                                          # (b)
        assert len(redo.runs) == launches and len(_reasons(seen)) == 1
        text = seen["notices"][-1][1]
        assert "first-dev.jsonl" in text and ("saved in refs/baton/backup" in text or "no backup confirmed" in text
                                              or "no uncommitted edits were found" in text)
        assert (wt / "half.txt").is_file() or refs(redo) or sh(wt, "git", "status", "--porcelain") == ""


def test_a_file_staged_in_one_version_and_changed_on_disk_is_backed_up_in_both(redo):
    redo.script = [edits(redo.logs / "first-dev.jsonl", staged_then_changed=True), implements()]
    redo.go()
    ref, = refs(redo)
    name = sh(redo.runs[0]["cwd"], "git", "ls-files").split("\n")[0]
    assert sh(redo.repo, "git", "show", f"{ref}~1:{name}") == "staged version"
    assert sh(redo.repo, "git", "show", f"{ref}:{name}") == "disk version"
    patch = (redo.logs / "first-dev.uncommitted.patch").read_text()
    assert "+staged version" in patch and "+disk version" in patch


def test_an_edit_added_after_the_backup_stays_in_the_worktree_and_the_run_hands_off(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    wt = Path(redo.env["WT_ROOT"], "agent-300")
    fault.on_label = {"git branch": (2, lambda: (wt / "foreign.txt").write_text("not the agent's\n"))}
    redo.go()
    assert (wt / "foreign.txt").read_text() == "not the agent's\n" and (wt / "half.txt").is_file()
    assert len(redo.runs) == 1 and _reasons(seen) == ["dev_run_failed"]
    assert "worktree changed after the backup" in seen["notices"][-1][1]


def test_an_edit_added_while_a_redo_waits_is_not_launched_on_and_is_kept(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = SCENARIOS["deferred-redo"](redo)
    redo.go()
    wt = Path(redo.runs[0]["cwd"])
    assert len(redo.runs) == 2 and record_path(redo).is_file()
    (wt / "between-ticks.txt").write_text("someone's edit\n")
    redo.script = [implements()]
    seen["events"].clear()
    redo.go()
    assert len(redo.runs) == 2 and (wt / "between-ticks.txt").is_file()
    assert _reasons(seen) == ["dev_run_failed"] and "clean check failed" in seen["notices"][-1][1]


def stop_at(redo, fault, label, nth=1):
    fault.on_label = {label: (nth, lambda: (_ for _ in ()).throw(Stopped(label)))}
    tick_stopped(redo)
    fault.on_label = {}


def test_a_stop_after_the_reset_hands_off_naming_the_backup_that_exists(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    entry, = json.loads(record_path(redo).read_text())
    assert entry["state"] == "in-progress" and entry["ref"].startswith(BACKUPS)
    wt = Path(redo.runs[0]["cwd"])
    assert sh(wt, "git", "status", "--porcelain") == ""
    redo.script = [implements()]
    redo.go()
    assert len(redo.runs) == 1 and f"saved in {entry['ref']}" in seen["notices"][-1][1]
    assert sh(redo.repo, "git", "rev-parse", "--verify", entry["ref"])


def test_a_stop_after_begin_on_a_run_with_no_edits_does_not_claim_edits(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [quiet(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    redo.script = [implements()]
    redo.go()
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and "no uncommitted edits were found" in text and "has uncommitted edits" not in text
    assert refs(redo) == []


def test_a_stop_before_the_backup_is_named_reports_no_backup_confirmed(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write note")
    redo.script = [implements()]
    redo.go()
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and "no backup confirmed" in text and "the worktree has uncommitted edits" in text


@pytest.fixture
def no_fresh_start(monkeypatch):
    def forbidden(*args):
        raise AssertionError("fresh_start ran before the recovery record was judged")
    monkeypatch.setattr(restart, "fresh_start", forbidden)


def test_an_unfinished_discard_hands_off_before_fresh_start_and_leaves_the_worktree(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    wt = Path(redo.runs[0]["cwd"])
    monkeypatch.setattr(restart, "fresh_start", lambda *a: (_ for _ in ()).throw(AssertionError("fresh_start")))
    redo.script = [implements()]
    redo.go()
    assert len(redo.runs) == 1 and _reasons(seen) == ["dev_run_failed"] and wt.is_dir()


def test_an_unreadable_record_hands_off_naming_it_before_fresh_start(redo, monkeypatch, no_fresh_start):
    seen = _watch_handoffs(monkeypatch)
    record_path(redo).write_text("{not json")
    t, rc = redo.go()
    assert rc == 80 and not redo.runs and _reasons(seen) == ["dev_run_failed"]
    assert str(record_path(redo)) in seen["notices"][-1][1]
    assert not record_path(redo).exists() and record_path(redo).with_name(record_path(redo).name + ".unreadable").is_file()
    assert not Path(redo.env["WT_ROOT"], "agent-300").exists()


def test_an_invalid_record_is_not_read_as_empty(redo, monkeypatch, no_fresh_start):
    seen = _watch_handoffs(monkeypatch)
    record_path(redo).write_text(json.dumps([{"kind": 3}]))
    redo.go()
    assert not redo.runs and _reasons(seen) == ["dev_run_failed"]


def test_a_failed_handoff_leaves_an_unreadable_record_and_the_next_tick_hands_off_again(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    real_stop = dev.stop
    monkeypatch.setattr(dev, "stop", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("runner stopped")))
    record_path(redo).write_text("garbage")
    with contextlib.suppress(RuntimeError):
        redo.go()
    assert record_path(redo).read_text() == "garbage"
    monkeypatch.setattr(dev, "stop", real_stop)
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and not redo.runs


def test_an_unfinished_recovery_on_a_closed_pr_worktree_hands_off_before_fresh_start(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    head = closed_pr(redo)
    wt = wt_of(redo)
    (wt / "half.txt").write_text("edit of the interrupted run\n")
    record_path(redo).write_text(json.dumps([
        {"kind": "interrupted", "vendor": "codex", "model": "m", "log": "a.jsonl", "patch": "", "final": False}]))
    monkeypatch.setattr(restart, "fresh_start", lambda *a: (_ for _ in ()).throw(AssertionError("fresh_start")))
    assert redo.make(*queue(redo)).run() in (0, 80)
    assert not redo.runs and wt.is_dir() and (wt / "half.txt").is_file()
    assert sh(wt, "git", "rev-parse", "HEAD") == head and refs(redo) == []
    assert _reasons(seen) == ["dev_run_failed"] and "closed PR" in seen["notices"][-1][1]


def test_an_interrupted_run_with_edits_ends_clean_with_a_backup_and_a_patch_and_the_redo_runs(redo):
    started = []

    def second(cwd, output):
        started.append(sh(cwd, "git", "status", "--porcelain"))
        return implements()(cwd, output)

    redo.script = [edits(redo.logs / "first-dev.jsonl"), second]
    t, rc = redo.go()
    assert rc == 80 and started == [""] and [r["vendor"] for r in redo.runs] == ["codex", "claude"]
    ref, = refs(redo)
    diff = sh(redo.repo, "git", "diff", "HEAD", ref)
    assert "half-done edit" in diff and "half.txt" in diff
    assert "half-done edit" in (redo.logs / "first-dev.uncommitted.patch").read_text()


def test_an_interrupted_run_without_edits_creates_no_backup_ref(redo):
    redo.script = [quiet(redo.logs / "first-dev.jsonl"), implements()]
    t, rc = redo.go()
    assert rc == 80 and len(redo.runs) == 2 and refs(redo) == []
    assert not (redo.logs / "first-dev.uncommitted.patch").exists()


def test_a_failed_export_does_not_fail_the_discard(redo):
    redo.script = [edits(redo.logs / "missing" / "first-dev.jsonl"), implements()]
    t, rc = redo.go()
    assert rc == 80 and len(redo.runs) == 2 and len(refs(redo)) == 1
    assert "the patch was not exported" in redo.log()
