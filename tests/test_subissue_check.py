"""The stale-facts check of a runner-created sub-issue before dev (#484, ADR 0020): `dev.run` on a fake
tick and GitHub client, the check's reply going through the production Claude adapter parser and
`agents.classify` from a fake CLI."""
import json
from pathlib import Path

import pytest
from test_tick import (  # noqa: F401  (fixtures)
    _reasons, _watch_handoffs, advised_dev, body_of, ctx, devrun, env, implements, move_main, re_context,
)
from conftest import sh

from baton import claude_cli, common, dev, git_retry, pick, recovery, spec, subissue_check, tick

PLAN = {"pieces": [{"id": "a", "title": "First", "scope": "s", "acceptance": ["- [ ] one"], "touches": ["x.py"],
                    "depends_on": []},
                   {"id": "b", "title": "Second", "scope": "s", "acceptance": ["- [ ] two"], "touches": ["y.py"],
                    "depends_on": ["a"]}]}
PRODUCTION_PICK = tick.Tick.pick_vendor   # taken before any fixture replaces it
FACTS = "The issue says `old.py`; `origin/main` has `new.py`."


@pytest.fixture
def child(devrun, monkeypatch):
    """Sub-issue 300 of parent 7 without a verdict plan; the claude CLI is faked; the dev run is the devrun's."""
    state = Path(devrun.env["STATE"])
    (state / "split-child-300").write_text(json.dumps({"repo": "owner/app", "parent": 7, "piece": "b"}))
    (state / "split-plan-7").write_text(json.dumps(PLAN))
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "")
    devrun.spec_loops, devrun.picks, devrun.cli, devrun.replies = [], [], [], []
    monkeypatch.setattr(tick.Tick, "spec_loop", lambda self, issue: devrun.spec_loops.append(issue) or True)

    def pick_vendor(self, role, mode, cands, **kwargs):
        devrun.picks.append((role, kwargs.get("ineligible", ())))
        if role == "dev" and devrun.production_pick:
            return PRODUCTION_PICK(self, role, mode, cands, **kwargs)
        return "claude" if role == "spec_reviewer" else "codex"
    devrun.production_pick = False
    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    fake_dev, real = dev.dispatch.dispatch, devrun.real_dispatch
    monkeypatch.setattr(dev.dispatch, "dispatch", lambda vendor, role, *a, **k: (
        real if role == "spec_review" else fake_dev)(vendor, role, *a, **k))

    def cli(args, log, minutes, child_env, **kwargs):
        reply = devrun.replies.pop(0)
        if callable(reply):
            reply = reply(kwargs["cwd"])
        devrun.cli.append({"cwd": kwargs["cwd"], "model": args[args.index("--model") + 1]})
        events = [{"type": "assistant", "parent_tool_use_id": None, "message": {"model": "claude-sonnet-4-6"}},
                  {"type": "result", "result": reply}]
        Path(log).write_text("\n".join(map(json.dumps, events)))
        return 0
    monkeypatch.setattr(claude_cli, "run_cli", cli)
    return devrun


def comments(child, *prefix):
    return [body_of(c) for c in child.gh.ran("issue", "comment", "300") if body_of(c).startswith(*prefix)]


def test_a_sub_issue_gets_the_check_instead_of_the_spec_loop_and_proceeds_to_dev(child):
    child.replies = [f"{FACTS}\nSPEC: accept"]
    child.script = [implements()]
    t, rc = child.go()
    assert rc == 80 and child.spec_loops == []
    verdict, = comments(child, "<!-- baton-verdict: accept by=claude -->")
    assert f"### Corrected facts\n\n{FACTS}" in verdict and "SPEC: accept" not in verdict
    dev_run, = child.runs
    assert dev_run["vendor"] == "codex" and dev_run["role"] == "dev"
    plan = Path(re_context(dev_run["prompt"])).read_text()
    assert f"<plan>\n{verdict}\n</plan>" in plan
    assert "`### Corrected facts`" in dev_run["prompt"]   # rule 2 of the dev prompt


def test_an_accept_without_a_note_carries_no_corrected_facts(child):
    child.replies = ["SPEC: accept"]
    child.script = [implements()]
    child.go()
    verdict, = comments(child, "<!-- baton-verdict: accept by=claude -->")
    assert "Corrected facts" not in verdict and len(child.runs) == 1


def test_the_reply_goes_through_the_adapter_and_is_classified_as_success(child, monkeypatch):
    from baton import agents
    seen = []
    classify = agents.classify
    monkeypatch.setattr(agents, "classify", lambda *a, **k: seen.append(classify(*a, **k)) or seen[-1])
    child.replies = ["x\nSPEC: accept", "why\nSPEC: changes"]
    child.script = [implements()]
    child.go()
    child.go()
    assert [status for status, _ in seen] == ["success", "success"]


def test_the_check_dispatches_the_followup_spec_review_route_and_dev_avoids_its_vendor(child, monkeypatch):
    from baton.config import Models
    routes = []
    route = Models.route
    monkeypatch.setattr(Models, "route", lambda self, role, vendor, **kw: routes.append((role, vendor, kw.get("followup")))
                        or route(self, role, vendor, **kw))
    child.replies = ["SPEC: accept"]
    child.script = [implements()]
    child.go()
    assert ("spec_review", "claude", True) in routes and not [r for r in routes if r[0] == "spec_reviewer"]
    assert child.picks == [("spec_reviewer", ()), ("dev", ("claude",))]


def test_dev_uses_the_checks_vendor_when_no_other_dev_vendor_can_run_now(child, monkeypatch):
    """The production picker: the only other dev vendor is on cooldown, so excluding the check's vendor defers."""
    child.production_pick = True
    seen = []

    def choose(env, role, current, mode, candidates, *, ineligible=(), **kwargs):
        seen.append(tuple(ineligible))
        if "claude" in ineligible:
            raise common.Deferred("pool", "codex is cooling down")
        return "claude"
    monkeypatch.setattr(pick, "choose", choose)
    child.replies = ["SPEC: accept"]
    child.script = [implements()]
    child.go()
    assert seen == [("claude",), ()] and child.runs[0]["vendor"] == "claude"


def test_the_check_reads_the_merged_siblings_change_in_a_temporary_checkout(child):
    main = move_main(child, ("sibling.txt", "delivered\n"))
    seen = {}

    def reviewer(cwd):
        seen.update(cwd=cwd, text=Path(cwd, "sibling.txt").read_text(), head=sh(cwd, "git", "rev-parse", "HEAD").strip(),
                    branch=sh(cwd, "git", "branch", "--show-current").strip())
        return "SPEC: accept"
    child.replies = [reviewer]
    child.script = [implements()]
    child.go()
    dev_wt = Path(child.env["WT_ROOT"], "agent-300")
    assert seen["text"] == "delivered\n" and seen["head"] == main and seen["branch"] == ""
    assert Path(seen["cwd"]) != dev_wt and not Path(seen["cwd"]).exists()


def test_changes_hands_off_without_splitting_or_dev_and_the_next_pickup_checks_again(child, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    child.replies = ["Too big now.\nSPEC: changes", "SPEC: accept"]
    child.script = [implements()]
    t, rc = child.go()
    assert rc == 80 and _reasons(seen) == ["subissue_check_handoff"] and not child.runs and child.spec_loops == []
    note, = comments(child, "<!-- baton-note by=claude -->")
    assert "Too big now." in note
    assert child.gh.ran("issue", "edit", "300", "-R", "owner/app", "--remove-label", "agent-wip",
                        "--add-label", "ready-for-human")
    assert not [c for c in child.gh.calls if "sub_issues" in " ".join(c) and "POST" in c]
    t, rc = child.go()   # the owner removed ready-for-human: the check runs again
    assert len(child.cli) == 2 and len(child.runs) == 1


@pytest.mark.parametrize("reply", ["no\nSPEC: split", "no\nSPEC: reject", "forgot the last line",
                                   "SPEC: acceptance", "SPEC: accept\nand then some prose", "SPEC: accept it",
                                   "SPEC: changes\nSPEC: split"])
def test_another_reply_requests_a_retry_and_without_a_grant_hands_off(child, monkeypatch, reply):
    seen, asked = _watch_handoffs(monkeypatch), []
    request = recovery.request
    monkeypatch.setattr(recovery, "request", lambda *a, **k: asked.append((a, k)) or request(*a, **k))
    child.replies = [reply]
    t, rc = child.go()
    (args, kwargs), = asked
    assert args[3:6] == ("spec_review_run_failed", "spec_reviewer", "claude")
    assert set(args[7]) == {"issue", "issue_body", "base"} and args[7] == args[8]()
    assert rc == 80 and _reasons(seen) == ["spec_review_run_failed"] and not child.runs and child.spec_loops == []


def test_a_failed_run_requests_a_retry(child, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    monkeypatch.setattr(claude_cli, "run_cli", lambda args, log, *a, **k: Path(log).write_text("") or 1)
    t, rc = child.go()
    assert rc == 80 and _reasons(seen) == ["spec_review_run_failed"] and not child.runs


@pytest.fixture
def granted(child, advised_dev, monkeypatch):
    """The advisor grants a retry on another vendor (the failed one is excluded): codex, whose check the fake
    runs on the same claude CLI."""
    advised_dev.action = "retry_step_other_vendor"
    advised_dev.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    monkeypatch.setattr(recovery.vendors, "_role_eligible", lambda role, env=None: ["claude", "codex"])
    monkeypatch.setattr(recovery.pick, "choose", lambda env, role, current, mode, candidates, **k: "codex")
    run = dev.dispatch.dispatch
    monkeypatch.setattr(dev.dispatch, "dispatch", lambda vendor, role, *a, **k: run(
        "claude" if role == "spec_review" else vendor, role, *a, **k))
    return child


def at_launch(child, states, reply="SPEC: accept"):
    """A fake CLI reply that records the saved grant's state at the moment the retry launches."""
    def observe(cwd):
        saved = recovery.load(child.make().env, "300", "300")
        states.append(saved["state"] if saved else None)
        return reply
    return observe


def test_a_grant_reruns_the_check_in_the_same_run_without_the_spec_loop(granted):
    states = []
    granted.replies = ["no verdict", at_launch(granted, states)]
    granted.script = [implements()]
    granted.go()
    assert len(granted.cli) == 2 and granted.spec_loops == [] and len(granted.runs) == 1
    assert states == ["dispatched"]   # consumed before the retry launched
    assert len(granted.advice_calls) == 1 and comments(granted, "<!-- baton-verdict: accept by=codex -->")
    assert recovery.load(granted.make().env, "300", "300") is None


def test_a_retry_excludes_the_failed_vendor_and_goes_to_an_eligible_alternate(granted, monkeypatch):
    ran = []
    real = dev.dispatch.dispatch
    monkeypatch.setattr(dev.dispatch, "dispatch", lambda vendor, role, *a, **k: (
        ran.append(vendor) if role == "spec_review" else None) or real(vendor, role, *a, **k))
    monkeypatch.setattr(recovery.pick, "choose", lambda env, role, current, mode, candidates, **k: "codex")
    granted.replies = ["no verdict", "SPEC: accept"]
    granted.go()
    _, actions = granted.advice_calls[0]   # the check's own decision; a later one is the dev run's
    assert "retry_step" not in actions and "retry_step_other_vendor" in actions
    assert ran[:2] == ["claude", "codex"]


def test_a_retry_hands_off_when_no_other_vendor_is_eligible(granted, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    monkeypatch.setattr(recovery.vendors, "_role_eligible", lambda role, env=None: ["claude"])
    granted.replies = ["no verdict"]
    granted.go()
    assert not granted.advice_calls and len(granted.cli) == 1 and not granted.runs
    assert _reasons(seen) == ["spec_review_run_failed"]


def edit_issue(child, reply):
    """A fake CLI reply that edits the issue body while the check runs."""
    def edited(cwd):
        child.gh.answers["issue view"]["body"] = "The owner rewrote the piece."
        return reply
    return edited


def test_a_verdict_on_a_body_the_owner_edited_meanwhile_is_not_posted(child, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    child.replies = [edit_issue(child, "SPEC: accept")]
    child.script = [implements()]
    t, rc = child.go()
    assert rc == 80 and not child.runs and not comments(child, "<!-- baton-verdict")
    assert _reasons(seen) == ["spec_review_run_failed"]


def test_a_retry_is_not_granted_for_a_body_the_owner_edited_meanwhile(granted):
    granted.replies = [edit_issue(granted, "no verdict"), "SPEC: accept"]
    granted.script = [implements()]
    granted.go()
    assert len(granted.cli) == 1 and not granted.runs and not comments(granted, "<!-- baton-verdict")


def test_a_restore_failure_leaves_the_checkout_for_the_owner(child, monkeypatch):
    removed = []
    real = git_retry.worktree_remove
    monkeypatch.setattr(git_retry, "worktree_remove", lambda *a, **k: removed.append(a) or real(*a, **k))
    real_dispatch = dev.dispatch.dispatch

    def dispatch(vendor, role, *a, **k):
        if role == "spec_review":
            raise common.RestoreFailed({"outcome": "RESULT: failed restore", "log": "x.log", "restore_check": "no trusted restore"})
        return real_dispatch(vendor, role, *a, **k)
    monkeypatch.setattr(dev.dispatch, "dispatch", dispatch)
    child.go()
    wt =Path(child.env["WT_ROOT"], "subcheck-300")
    assert wt.exists() and [a[1] for a in removed] == []


def defers_once(granted, monkeypatch):
    """The granted retry's launch is deferred by a short block."""
    real = dev.dispatch.dispatch
    state = {"left": 1}

    def dispatch(vendor, role, *a, **k):
        if role == "spec_review" and len(granted.cli) == 1 and state["left"]:
            state["left"] -= 1
            return {"rc": 75, "defer": "claude is busy", "outcome": "", "reply": "", "model": "", "status": "busy"}
        return real(vendor, role, *a, **k)
    monkeypatch.setattr(dev.dispatch, "dispatch", dispatch)


def test_a_deferred_grant_resumes_on_the_next_dev_run(granted, monkeypatch):
    defers_once(granted, monkeypatch)
    states = []
    granted.replies = ["no verdict", at_launch(granted, states)]
    granted.script = [implements()]
    t, rc = granted.go()
    assert len(granted.cli) == 1 and not granted.runs
    assert recovery.load(granted.make().env, "300", "300")["state"] == "granted"   # settled, not dispatched
    t, rc = granted.go()
    assert states == ["dispatched"]   # the resumed launch consumed the grant first
    assert len(granted.cli) == 2 and len(granted.runs) == 1 and granted.spec_loops == []
    assert len(granted.advice_calls) == 1 and recovery.load(granted.make().env, "300", "300") is None


def test_a_grant_already_dispatched_hands_off_without_a_vendor_or_dev(granted, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    defers_once(granted, monkeypatch)
    granted.replies = ["no verdict", "SPEC: accept"]
    granted.go()
    env = granted.make().env
    recovery.persist(env, {**recovery.load(env, "300", "300"), "state": "dispatched"})
    t, rc = granted.go()
    assert rc == 80 and len(granted.cli) == 1 and not granted.runs
    assert _reasons(seen) == ["spec_review_run_failed"]


def test_an_issue_that_is_not_a_sub_issue_still_gets_the_spec_loop(child, monkeypatch):
    Path(child.env["STATE"], "split-child-300").unlink()
    plans = [""]
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: plans[0])

    def loop(self, issue):
        child.spec_loops.append(issue)
        plans[0] = "the agreed plan"
        return True
    monkeypatch.setattr(tick.Tick, "spec_loop", loop)
    child.script = [implements()]
    child.go()
    assert child.spec_loops == ["300"] and not child.cli
