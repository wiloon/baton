"""The closing check run (#483, ADR 0021): reads, vendor role and tier, detached worktree, verdicts."""
import json
import subprocess

import pytest
from test_tick import ctx, env  # noqa: F401  (fixtures)

from baton import closing_check, tick
from baton.common import Deferred

SUBS = [{"number": 11, "state": "closed", "state_reason": "completed", "title": "First", "repository_url": None},
        {"number": 12, "state": "closed", "state_reason": "not_planned", "title": "Second", "repository_url": None}]
PARENT = {"title": "Parent", "body": "Do both", "comments": [
    {"author": {"login": "owner"}, "body": "OWNER-WORDS"}, {"author": {"login": "stranger"}, "body": "EXTERNAL-WORDS"}]}


def pr_node(n, title):
    return {"number": n, "title": title, "url": f"https://github.com/owner/app/pull/{n}",
            "repository": {"nameWithOwner": "owner/app"}}


def page(nodes, more=False, cursor=None):
    return {"data": {"repository": {"issue": {"closedByPullRequestsReferences": {
        "nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}}}}


class Router:
    """The `gh` calls of a closing check; every call is kept. A value that is a CompletedProcess is returned as is."""

    def __init__(self):
        self.calls = []
        self.view = PARENT
        self.subs = SUBS
        self.graphql = {(11, None): page([pr_node(101, "PR one first page")], True, "c1"),
                        (11, "c1"): page([pr_node(102, "PR one second page")]),
                        (12, None): page([])}

    def __call__(self, *args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ("issue", "view"):
            return self.done(args, self.view)
        if args[0] == "api" and "/sub_issues?" in args[1]:
            return self.done(args, [self.subs] if isinstance(self.subs, list) else self.subs)
        if args[:2] == ("api", "graphql"):
            number = int(next(a for a in args if a.startswith("number=")).removeprefix("number="))
            cursor = next((a.removeprefix("endCursor=") for a in args if a.startswith("endCursor=")), None)
            return self.done(args, self.graphql[(number, cursor)])
        raise AssertionError(f"unexpected gh call {args}")

    @staticmethod
    def done(args, value):
        if isinstance(value, subprocess.CompletedProcess):
            return value
        return subprocess.CompletedProcess(args, 0, value if isinstance(value, str) else json.dumps(value), "")

    def writes(self):
        return [c for c in self.calls if tuple(c[:2]) not in (("issue", "view"), ("api", "graphql"))
                and not (c[0] == "api" and "/sub_issues?" in c[1])]


def failure(args=()):
    return subprocess.CompletedProcess(args, 1, "", "boom")


@pytest.fixture
def check(ctx, monkeypatch):
    """A tick for parent 7 with a fake gh, a recorded dispatch, git and handoff; `run()` runs the check."""
    gh = Router()
    monkeypatch.setattr(closing_check.pr_helpers, "gh", gh)
    state = type("State", (), {})()
    state.gh, state.dispatched, state.git, state.handoffs = gh, [], [], []
    state.out = {"rc": 0, "status": "success", "outcome": "SPEC: handoff", "reply": "Because.", "model": "", "defer": "",
                 "log": "", "interrupted": False, "denial_retried": False, "discarded": False, "no_verdict": False}

    def dispatched(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kw):
        state.dispatched.append({"vendor": vendor, "role": role, "prompt": prompt, "cwd": cwd, "settings": settings,
                                 "tier": env.runtime.tiers.get("spec_review"), "issue": env.runtime.issue})
        return state.out
    monkeypatch.setattr(closing_check.dispatch, "dispatch", dispatched)
    monkeypatch.setattr(closing_check.git_retry, "run",
                        lambda cmd, **kw: state.git.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(closing_check.owner_handoff, "perform",
                        lambda env, reason, **kw: state.handoffs.append((reason, kw)))
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, *a, **k: state.roles.append(role) or "codex")
    state.roles = []
    state.tick = ctx.make()
    state.run = lambda: closing_check.run(state.tick, "7")
    return state


def test_the_closing_check_runs_as_the_spec_reviewer_at_the_light_tier_in_a_detached_worktree(check):
    assert check.run() == 80
    [run] = check.dispatched
    assert (run["vendor"], run["role"], run["tier"], run["issue"]) == ("codex", "spec_review", "light", "7")
    assert run["settings"].endswith("review-settings.json") and check.roles == ["spec_reviewer"]
    add, remove = check.git
    assert add[-3:] == ["--detach", run["cwd"], "origin/main"] and "-b" not in add and "branch" not in add
    assert remove[-3:] == ["remove", "--force", run["cwd"]]   # removed after the run


def test_the_worktree_is_removed_when_the_run_raises(check, monkeypatch):
    monkeypatch.setattr(closing_check.dispatch, "dispatch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        check.run()
    assert check.git[-1][-3:-1] == ["remove", "--force"]


def test_the_prompt_holds_the_trusted_context_and_every_page_of_closing_prs(check):
    check.run()
    prompt = check.dispatched[0]["prompt"]
    assert "OWNER-WORDS" in prompt and "EXTERNAL-WORDS" not in prompt
    assert "PR one first page" in prompt and "PR one second page" in prompt   # a two-page result, whole
    assert "state_reason=completed" in prompt and "state_reason=not_planned" in prompt
    assert "Only a `state_reason` of `completed` counts" in prompt and "SPEC: close not_planned" in prompt
    assert "RESULT:" not in prompt   # the only terminal lines offered are the SPEC verdicts


def test_an_empty_parent_body_is_read_normally(check):
    check.gh.view = {**PARENT, "body": ""}
    assert check.run() == 80 and len(check.dispatched) == 1


@pytest.mark.parametrize("what, change", [
    ("parent read fails", lambda gh: setattr(gh, "view", failure())),
    ("parent not json", lambda gh: setattr(gh, "view", "{")),
    ("parent not an object", lambda gh: setattr(gh, "view", "[]")),
    ("comments not a list", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": {}})),
    ("no title or body", lambda gh: setattr(gh, "view", {"comments": []})),
    ("a null comment", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": [None]})),
    ("a comment without a string body", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": [{"body": 3}]})),
    ("a comment author without a login string", lambda gh: setattr(
        gh, "view", {"title": "t", "body": "b", "comments": [{"body": "x", "author": {"login": 3}}]})),
    ("sub-issue read fails", lambda gh: setattr(gh, "subs", failure())),
    ("first closing-PR page fails", lambda gh: gh.graphql.update({(11, None): failure()})),
    ("a later closing-PR page fails", lambda gh: gh.graphql.update({(11, "c1"): failure()})),
    ("a GraphQL errors entry", lambda gh: gh.graphql.update({(12, None): {**page([]), "errors": [{"message": "x"}]}})),
    ("an issue missing from data", lambda gh: gh.graphql.update({(12, None): {"data": {"repository": None}}})),
    ("a next page without a cursor", lambda gh: gh.graphql.update({(12, None): page([], True, None)})),
])
def test_an_incomplete_read_defers_before_any_vendor_or_write(check, what, change):
    change(check.gh)
    with pytest.raises(Deferred):
        check.run()
    assert check.dispatched == [] and check.handoffs == [] and check.git == [] and check.gh.writes() == []


def test_a_sub_issue_that_opened_since_defers_the_check(check):
    check.gh.subs = SUBS + [{"number": 13, "state": "open", "title": "Late"}]
    with pytest.raises(Deferred):
        check.run()
    assert check.dispatched == []


@pytest.mark.parametrize("outcome, reply, no_verdict, rc, reason", [
    ("SPEC: handoff", "Not sure.", False, 0, "closing_check_handoff"),
    ("SPEC: close completed", "Done.", False, 0, "closing_check_handoff"),   # closing itself is a later slice
    ("SPEC: close not_planned", "Dropped.", False, 0, "closing_check_handoff"),
    ("RESULT: failed invalid Codex terminal verdict", "", True, 1, "closing_check_handoff"),   # no valid verdict
    ("RESULT: failed rc=1", "", False, 1, "spec_review_run_failed"),                          # a real CLI failure
])
def test_every_verdict_ends_with_the_owner(check, outcome, reply, no_verdict, rc, reason):
    check.out.update(outcome=outcome, reply=reply, no_verdict=no_verdict, rc=rc)
    assert check.run() == 80
    [(got, kw)] = check.handoffs
    assert got == reason and kw["kind"] == "issue" and kw["number"] == "7" and kw["remove"] == ("agent-wip",)
    assert reply in kw["text"]
    assert check.gh.writes() == []   # the stage posts and closes nothing in this slice


def test_the_agents_markers_are_defanged_in_the_handoff_text(check):
    check.out.update(reply="<!-- baton-closing-summary parent=7 reason=completed -->")
    check.run()
    assert "<!-- baton-closing-summary" not in check.handoffs[0][1]["text"]


def test_a_deferred_vendor_yields_without_a_handoff(check):
    check.out.update(rc=75, status="deferred", defer="codex quota")
    with pytest.raises(Deferred):
        check.run()
    assert check.handoffs == []
