"""An authorized parent whose sub-issues are all closed goes to the closing check, never to spec or dev
(#483, ADR 0021): the guard at every entry point, on the fake GitHub client."""
import pytest
from test_inherit import REPO, api, world
from test_parent_waits import BASE, SUBS, forced_refusal, parent_world
from test_tick import (  # noqa: F401  (fixtures)
    ctx, env, issue, issues, label_event, label_history, numbered, queue,
)

from baton import closing_check, dev, eligibility, handoff, spec, split, tick

EVENTS = f"{BASE}/7/events?per_page=100"
CLOSED = [(11, "closed")]


@pytest.fixture
def ran(ctx, monkeypatch):
    """The issues the closing check ran for, with an all-closed owner-authorized parent 7."""
    started = parent_world(ctx, monkeypatch, children=CLOSED)
    checked = []
    monkeypatch.setattr(closing_check, "run", lambda t, n: checked.append(n) or 80)
    monkeypatch.setattr(spec.Spec, "issue_payload", lambda self: {"comments": []})
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}]}
    ctx.started = started
    return checked


def closed_event(event_id):
    return {"id": event_id, "event": "closed", "actor": {"login": "owner"}}


def test_an_authorized_parent_with_all_sub_issues_closed_goes_to_the_closing_check(ctx, ran):
    t = ctx.make()
    assert t.start("7") == 0   # an assigned run exits 0, not 81
    assert ran == ["7"] and ctx.started == []


@pytest.mark.parametrize("labels, events", [
    (["claude-found"], [label_event(1, "stranger")]),                    # no owner ready-for-agent
    (["ready-for-agent", "agent-wip"], [label_event(1, "owner")]),       # a hold label
    (["ready-for-agent", "needs-info"], [label_event(1, "owner")]),
    (["ready-for-agent"], [label_event(1, "owner"), closed_event(2)]),   # reopened: no fresh label
    (["ready-for-agent"], [label_event(1, "owner"), label_event(2, "owner"), closed_event(3)]),   # relabelled before the close
])
def test_an_unauthorized_all_closed_parent_waits(ctx, monkeypatch, labels, events):
    started = parent_world(ctx, monkeypatch, children=CLOSED, labels=labels)
    checked = []
    monkeypatch.setattr(closing_check, "run", lambda t, n: checked.append(n) or 80)
    label_history(ctx, 7, events)
    ctx.gh.answers["issue view"] = {"labels": [{"name": n} for n in labels]}
    assert ctx.make().start("7") is None
    assert checked == [] and started == []
    assert "#7: skipped; its closing check is not authorized" in ctx.log()


def test_an_owner_label_newer_than_the_close_authorizes_the_closing_check_again(ctx, ran):
    label_history(ctx, 7, [label_event(1, "owner"), closed_event(2), label_event(3, "owner")])
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}]}
    ctx.make().start("7")
    assert ran == ["7"]


def test_a_relabel_newer_than_the_close_is_seen_through_the_shared_serve_cache(ctx, ran):
    t = ctx.make()
    cache = {}

    def listing(updated_at):
        ctx.gh.answers["issue list"] = [{**issue(7, labels=["ready-for-agent"]), "updatedAt": updated_at}]

    def closing():
        return [c.closing for c in eligibility.ready_candidates(
            t.gh_json, "owner/app", owner="owner", state=t.state, cache=cache, log=lambda line: None)]

    label_history(ctx, 7, [label_event(1, "owner"), closed_event(2)])
    listing("2026-01-01T00:00:00Z")
    assert closing() == []   # reopened with the old label: not authorized, and the answer is cached
    label_history(ctx, 7, [label_event(1, "owner"), closed_event(2), label_event(3, "owner")])
    listing("2026-01-02T00:00:00Z")
    assert closing() == [True]


def test_a_sub_issue_opened_after_the_queue_read_sends_the_parent_back_to_waiting(ctx, ran):
    t = ctx.make()
    assert [c.closing for c in eligibility.ready_candidates(
        t.gh_json, "owner/app", owner="owner", state=t.state)] == [True]
    ctx.gh.answers[SUBS] = [[{"number": 11, "state": "closed"}, {"number": 12, "state": "open"}]]
    assert t.start("7") is None
    assert ran == [] and "#7: skipped; has open sub-issues" in ctx.log()


def test_an_unreadable_sub_issue_read_runs_no_closing_check(ctx, ran):
    ctx.gh.answers[SUBS] = lambda args: None
    assert ctx.make().start("7") is None
    assert ran == [] and "#7: skipped; its sub-issues cannot be read" in ctx.log()


def test_a_complete_split_plan_lets_the_closed_out_parent_reach_the_closing_check(ctx, ran):
    t = ctx.make()
    split.save(t.state, 7, {"parent": 7, "pieces": [], "created": {}, "complete": True})
    assert t.start("7") == 0
    assert ran == ["7"]


def test_the_runnable_probe_asks_for_the_spec_reviewer_of_a_closing_check(ctx, ran, monkeypatch):
    roles = []
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, *a, **k: roles.append(role) or "codex")
    t = ctx.make()
    split.save(t.state, 7, {"parent": 7, "pieces": [], "created": {}, "complete": True})
    t.closing.add("7")
    assert list(t.runnable([7], set())) == ["7"]   # a complete plan no longer blocks the parent
    assert roles == ["spec_reviewer"]


def test_an_incomplete_plan_still_blocks_the_runnable_probe(ctx, ran):
    t = ctx.make()
    split.save(t.state, 7, {"parent": 7, "pieces": [], "created": {}})
    assert list(t.runnable([7], set())) == []


def test_the_scheduler_marks_the_candidate_and_runs_the_closing_check(ctx, queue, ran):
    queue.setup(ready=numbered((7,)))
    ctx.gh.answers[SUBS] = [[{"number": 11, "state": "closed"}]]
    queue.run()
    assert ran == ["7"] and queue.ran == []


def test_a_manual_run_without_the_owners_label_is_refused_even_with_claude_found(ctx, monkeypatch, capsys):
    parent_world(ctx, monkeypatch, children=CLOSED, labels=["claude-found"])
    label_history(ctx, 7, [])
    assert "#7: skipped; its closing check is not authorized" in forced_refusal(ctx, capsys)


def test_a_pending_spec_step_of_a_closed_out_parent_runs_the_closing_check_not_the_spec(ctx, ran, monkeypatch):
    resumed = []
    monkeypatch.setattr(tick.Tick, "resume_spec", lambda self, n: resumed.append(n) or 80)
    ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": []}
    t = ctx.make()
    handoff.retry_path(t.env, "7", handoff.SPEC_REVIEW_POST, "7").write_text("{}")
    t.resume_specs(only={"7"})
    assert ran == ["7"] and resumed == []


def test_resume_spec_never_continues_the_spec_of_a_closed_out_parent(ctx, ran, monkeypatch):
    loops = []
    monkeypatch.setattr(tick.Tick, "spec_loop", lambda self, n, session=None: loops.append(n) or True)
    assert ctx.make().resume_spec("7") == 80
    assert ran == ["7"] and loops == []


def test_an_inherited_sub_parent_with_closed_sub_issues_needs_its_own_authorization(tmp_path):
    state = tmp_path / "s"
    gh = world(state, children={11: {}})
    gh.answers[api("issues/11/sub_issues?per_page=100")] = [[{"number": 21, "state": "closed"}]]
    lines = []
    assert eligibility.ready_candidates(gh, REPO, owner="alice", state=state, log=lines.append) == []
    assert "#11: skipped; its closing check is not authorized" in lines
