"""The tick: released slots (#155), settlement records and ownership, stalled PRs (#265), and unreconcilable PR-opening records.

Split from tests/test_tick.py (#897); the shared fixtures and helpers stay there.
"""

import json
from pathlib import Path
import subprocess

import pytest

from baton import dev, handoff, merge, spec, tick
from conftest import sh
from test_tick import (  # noqa: F401  (fixtures)
    _reasons, _watch_handoffs, checkpoint, ctx, devrun, env, flight, history, issue, label_event, label_history,
    ready_for_human, rest_pr, set_branch_history, stuck_records, wip,
)


def released(ctx, n):
    return [c for c in ctx.gh.calls if c[:3] == ["issue", "edit", str(n)] and "agent-wip" in c]


def test_an_issue_whose_only_pr_was_closed_is_released_and_the_next_one_starts(ctx, monkeypatch):
    wip(ctx, ready=[issue(12)])
    history(ctx, 5, closed=[146])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "12"
    assert released(ctx, 5) and "#5: released agent-wip (no open PR)" in ctx.log()


def test_a_released_issue_that_is_not_eligible_is_not_started(ctx):
    wip(ctx, ready=[issue(12, labels=["ready-for-agent", "needs-info"])])
    history(ctx, 5, closed=[146])
    assert ctx.make().next_issue() == ""
    assert released(ctx, 5)


def test_the_newest_pr_decides_not_an_older_merged_one(ctx):
    wip(ctx)
    history(ctx, 5, closed=[9], merged=[7])
    ctx.make().next_issue()
    assert released(ctx, 5)


def test_an_unsettled_merge_keeps_the_label_without_holding_a_slot(ctx, monkeypatch):
    wip(ctx, ready=[issue(12)])
    history(ctx, 5, merged=[7])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "12"
    assert not released(ctx, 5) and "#5: merged PR #7 is not settled" in ctx.log()


def test_a_settled_merge_releases_the_label(ctx):
    wip(ctx)
    history(ctx, 5, merged=[7])
    ctx.path("task-merged-pr-7").touch()
    ctx.make().next_issue()
    assert released(ctx, 5)


@pytest.mark.parametrize("failure", ["lookup", "label"])
def test_a_failed_release_leaves_the_label_and_does_not_block_another_issue(ctx, monkeypatch, failure):
    wip(ctx, ready=[issue(12)])
    history(ctx, 5, closed=[146], fail=failure == "lookup")
    if failure == "label":
        ctx.gh.fails.add("issue edit")
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "12"
    assert "#5:" in ctx.log() and "not released" in ctx.log()


def test_run_releases_a_closed_pr_issue_and_dispatches_dev_for_the_next(ctx, monkeypatch):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    wip(ctx, ready=[issue(12)])
    history(ctx, 5, closed=[146])
    assert ctx.make().run() == 0
    assert released(ctx, 5) and "#5: released agent-wip (no open PR)" in ctx.log()
    assert started == ["12"]


@pytest.mark.parametrize("failure", ["unsettled", "lookup"])
def test_run_keeps_an_unreleasable_label_uncounted_and_starts_another(ctx, monkeypatch, failure):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    wip(ctx, ready=[issue(12)])
    if failure == "unsettled":
        history(ctx, 5, merged=[7])
    else:
        history(ctx, 5, closed=[146], fail=True)
    assert ctx.make().run() == 0
    assert not released(ctx, 5)
    assert started == ["12"]


# --- settlement records, ownership, worktree selection & intent reconciliation (#155) ----------------------------
REAL_REMOVE_WORKTREE = merge.remove_worktree


def test_numberless_intent_for_old_merged_partial_pr_settles_and_enables_next_slice(devrun, monkeypatch):
    monkeypatch.setattr(merge, "remove_worktree", REAL_REMOVE_WORKTREE)
    wt = Path(devrun.env["WT_ROOT"]) / "agent-300"
    sh(devrun.repo, "git", "worktree", "add", "-q", "-b", "agent/issue-300", str(wt), "origin/main")
    (wt / "slice1.txt").write_text("one\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "slice 1")
    head = sh(wt, "git", "rev-parse", "HEAD")
    base = sh(devrun.repo, "git", "rev-parse", "origin/main")
    sh(wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(devrun.repo, "git", "fetch", "-q", "origin")

    intent_path = dev.opening_path(devrun.make(), "300")
    dev.save_opening(intent_path, {
        "issue": "300", "branch": "agent/issue-300", "wt": str(wt),
        "vendor": "codex", "model": "gpt-x", "head": head, "base": base,
    })
    body = "<!-- baton-task issue=300 completion=partial -->\n\nRefs #300\n\n## Acceptance advanced\n- one\n"
    devrun.gh.answers["pr list"] = []
    set_branch_history(devrun, "agent/issue-300", [[
        rest_pr(301, "agent/issue-300", merged_at="2025-01-01T00:00:00Z", sha=head, body=body)
    ]])
    set_branch_history(devrun, "cursor/issue-300", [[]])
    devrun.gh.answers["pr view"] = {"headRefName": "agent/issue-300", "body": body}
    devrun.gh.answers["issue view"] = lambda args: "OPEN\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    after_calls = []
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda pr, issue: after_calls.append(("follow_ups", pr, issue)))
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda pr, issue: after_calls.append(("owner_actions", pr, issue)))

    assert devrun.make().run() == 0
    assert not intent_path.exists()
    assert devrun.path("task-merged-pr-301").exists()
    assert not devrun.path("task-settle-pr-301.json").exists()
    assert not wt.exists()
    assert ("follow_ups", "301", "300") in after_calls and ("owner_actions", "301", "300") in after_calls
    edits = [c for c in devrun.gh.ran("issue", "edit", "300") if "--remove-label" in c and "agent-wip" in c]
    assert edits and "--add-label" in edits[0] and "ready-for-agent" in edits[0]


def test_complete_merged_pr_settles_across_two_ticks_via_record(ctx, monkeypatch):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    after_calls = []
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda pr, issue: after_calls.append(("follow_ups", pr, issue)))
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda pr, issue: after_calls.append(("owner_actions", pr, issue)))

    body = "<!-- baton-task issue=5 completion=complete -->\n\nCloses #5\n"
    wip(ctx, n=5, ready=[issue(12)])
    set_branch_history(ctx, "agent/issue-5", [[
        rest_pr(7, "agent/issue-5", merged_at="2025-01-01T00:00:00Z", body=body)
    ]])
    set_branch_history(ctx, "cursor/issue-5", [[]])
    ctx.gh.answers["pr view"] = {"headRefName": "agent/issue-5", "body": body}
    ctx.gh.answers["issue view"] = lambda args: "OPEN\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}

    assert ctx.make().run() == 0
    assert ctx.path("task-settle-pr-7.json").exists()
    assert not ctx.path("task-merged-pr-7").exists()
    assert not released(ctx, 5)
    assert started == ["12"]

    # Second tick: issue #5 is closed and absent from open listing; retry settles it.
    started.clear()
    ctx.gh.answers["issue list"] = []
    ctx.gh.answers["issue view"] = lambda args: "CLOSED\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    assert ctx.make().run() == 0
    assert ctx.path("task-merged-pr-7").exists()
    assert not ctx.path("task-settle-pr-7.json").exists()
    edits = [c for c in ctx.gh.ran("issue", "edit", "5") if "--remove-label" in c]
    assert edits and "agent-wip" in edits[-1] and "ready-for-agent" in edits[-1]


@pytest.mark.parametrize("mode", ["numberless_intent", "numbered_intent", "numbered_intent_and_checkpoint", "checkpoint_only"])
def test_intent_and_checkpoint_settle_merged_pr_after_issue_closed(ctx, monkeypatch, mode):
    after_calls = []
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda pr, issue: after_calls.append(("follow_ups", pr, issue)))
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda pr, issue: after_calls.append(("owner_actions", pr, issue)))
    body = "<!-- baton-task issue=5 completion=complete -->\n\nCloses #5\n"
    head, base = "a" * 40, "b" * 40
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"

    intent_path = dev.opening_path(ctx.make(), "5")
    if mode in ("numberless_intent", "numbered_intent", "numbered_intent_and_checkpoint"):
        intent = {"issue": "5", "branch": "agent/issue-5", "wt": str(wt), "vendor": "codex",
                  "model": "gpt-x", "head": head, "base": base}
        if mode != "numberless_intent":
            intent["pr"] = "7"
        dev.save_opening(intent_path, intent)
    if mode in ("numbered_intent_and_checkpoint", "checkpoint_only"):
        checkpoint(ctx, pr="7", ISSUE="5")

    ctx.gh.answers["issue list"] = []
    ctx.gh.answers["pr list"] = []
    set_branch_history(ctx, "agent/issue-5", [[
        rest_pr(7, "agent/issue-5", merged_at="2025-01-01T00:00:00Z", sha=head, body=body)
    ]])
    set_branch_history(ctx, "cursor/issue-5", [[]])
    view_payload = {"state": "MERGED", "headRefName": "agent/issue-5", "headRefOid": "c" * 40,
                    "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
                    "author": {"login": "owner"}, "body": body, "labels": []}
    ctx.gh.answers["pr view"] = lambda args: "MERGED\n" if "--jq" in args else view_payload
    ctx.gh.answers["issue view"] = lambda args: "CLOSED\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}

    assert ctx.make().run() == 0
    assert ctx.path("task-merged-pr-7").exists()
    assert not intent_path.exists()
    assert not ctx.path("review-pending-7").exists()
    assert not ctx.path("task-settle-pr-7.json").exists()


@pytest.mark.parametrize("mode", ["numbered_intent_and_checkpoint", "checkpoint_only"])
def test_failed_record_write_keeps_intent_or_checkpoint(ctx, monkeypatch, mode):
    body = "<!-- baton-task issue=5 completion=complete -->\n\nCloses #5\n"
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"
    intent_path = dev.opening_path(ctx.make(), "5")
    if mode == "numbered_intent_and_checkpoint":
        dev.save_opening(intent_path, {"issue": "5", "pr": "7", "branch": "agent/issue-5", "wt": str(wt),
                                       "vendor": "codex", "model": "gpt-x", "head": "a" * 40, "base": "b" * 40})
    checkpoint(ctx, pr="7", ISSUE="5")
    view_payload = {"state": "MERGED", "headRefName": "agent/issue-5", "baseRefName": "main",
                    "isCrossRepository": False, "author": {"login": "owner"}, "body": body}
    ctx.gh.answers["pr view"] = lambda args: "MERGED\n" if "--jq" in args else view_payload
    monkeypatch.setattr(tick.Tick, "record_merged_settlement", lambda self, pr, issue: False)

    ctx.make().run()
    if mode == "numbered_intent_and_checkpoint":
        # the failed settlement write is inside the recovery boundary: the record is set aside (#502)
        assert not intent_path.exists() and len(stuck_records(ctx)) == 1
    assert ctx.path("review-pending-7").exists()


def test_failed_settlement_keeps_record_without_blocking_other_work(ctx, monkeypatch):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    ctx.path("task-settle-pr-7.json").write_text(json.dumps({"pr": "7", "issue": "5"}) + "\n")
    body = "<!-- baton-task issue=5 completion=partial -->\n\nRefs #5\n"
    set_branch_history(ctx, "agent/issue-5", [[]])
    set_branch_history(ctx, "cursor/issue-5", [[]])
    ctx.gh.answers["pr view"] = {"headRefName": "agent/issue-5", "body": body}
    ctx.gh.answers["issue view"] = lambda args: subprocess.CompletedProcess(args, 1, "", "boom") if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    ctx.gh.answers["issue list"] = lambda args: [] if ("agent-wip" in args or "claude-found" in args) else [issue(12)]
    label_history(ctx, 12, [label_event(1, "owner")])

    assert ctx.make().run() == 0
    assert ctx.path("task-settle-pr-7.json").exists()
    assert not ctx.path("task-merged-pr-7").exists()
    assert started == ["12"]


@pytest.mark.parametrize("path_kind", ["scan", "record", "intent"])
def test_superseded_merged_partial_pr_leaves_task_alone_on_every_path(ctx, monkeypatch, path_kind):
    monkeypatch.setattr(merge, "remove_worktree", REAL_REMOVE_WORKTREE)
    after_calls = []
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda pr, issue: after_calls.append(("follow_ups", pr, issue)))
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda pr, issue: after_calls.append(("owner_actions", pr, issue)))
    wt_root = Path(ctx.env["WT_ROOT"])
    wt_root.mkdir(exist_ok=True)
    wt_grok = wt_root / "cursor-5"
    wt_agent = wt_root / "agent-5"
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "cursor/issue-5", str(wt_grok), "origin/main")
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "agent/issue-5", str(wt_agent), "origin/main")

    body7 = "<!-- baton-task issue=5 completion=partial -->\n\nRefs #5\n"
    head7 = sh(wt_grok, "git", "rev-parse", "HEAD")
    wip(ctx, n=5)
    set_branch_history(ctx, "cursor/issue-5", [[
        rest_pr(7, "cursor/issue-5", merged_at="2025-01-01T00:00:00Z", sha=head7, body=body7)
    ]])
    set_branch_history(ctx, "agent/issue-5", [[
        rest_pr(9, "agent/issue-5", merged_at=None, body="Refs #5")
    ]])
    ctx.gh.answers["pr view"] = {"state": "MERGED", "headRefName": "cursor/issue-5", "headRefOid": head7,
                                 "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
                                 "author": {"login": "owner"}, "body": body7, "labels": []}
    ctx.gh.answers["issue view"] = lambda args: "OPEN\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    if path_kind == "scan":
        ctx.gh.answers["pr list"] = lambda args: [
            {"number": 7, "headRefName": "cursor/issue-5", "body": body7,
             "comments": [{"author": {"login": "owner"}, "body": "<!-- baton-review by=codex -->\nLGTM"}]}
        ] if "--state" in args and args[args.index("--state") + 1] == "merged" else []
    elif path_kind == "record":
        ctx.path("task-settle-pr-7.json").write_text(json.dumps({"pr": "7", "issue": "5"}) + "\n")
    else:
        dev.save_opening(dev.opening_path(ctx.make(), "5"), {
            "issue": "5", "pr": "7", "branch": "cursor/issue-5", "wt": str(wt_grok),
            "vendor": "codex", "model": "gpt-x", "head": head7, "base": head7,
        })

    assert ctx.make().run() == 0
    assert ctx.path("task-merged-pr-7").exists()
    assert not ctx.path("task-settle-pr-7.json").exists()
    assert wt_grok.is_dir() and wt_agent.is_dir()
    assert "PR #7: superseded by PR #9; task left alone" in ctx.log()
    assert ("follow_ups", "7", "5") in after_calls
    # Part 1 release still ran for #5 because its newest PR #9 is closed.
    assert released(ctx, 5)
    assert not [c for c in ctx.gh.ran("issue", "edit", "5") if "--add-label" in c]


def test_failed_newer_pr_lookup_changes_nothing_and_retries(ctx, monkeypatch):
    monkeypatch.setattr(merge, "remove_worktree", REAL_REMOVE_WORKTREE)
    wt_root = Path(ctx.env["WT_ROOT"])
    wt_root.mkdir(exist_ok=True)
    wt_grok = wt_root / "cursor-5"
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "cursor/issue-5", str(wt_grok), "origin/main")
    ctx.path("task-settle-pr-7.json").write_text(json.dumps({"pr": "7", "issue": "5"}) + "\n")
    body7 = "<!-- baton-task issue=5 completion=partial -->\n\nRefs #5\n"
    set_branch_history(ctx, "cursor/issue-5", [[rest_pr(7, "cursor/issue-5", merged_at="2025-01-01T00:00:00Z", body=body7)]])
    set_branch_history(ctx, "agent/issue-5", [], fail=True)
    ctx.gh.answers["pr view"] = {"headRefName": "cursor/issue-5", "body": body7}
    ctx.gh.answers["issue view"] = lambda args: "OPEN\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    ctx.gh.answers["issue list"] = []

    assert ctx.make().run() == 0
    assert ctx.path("task-settle-pr-7.json").exists()
    assert not ctx.path("task-merged-pr-7").exists()
    assert wt_grok.is_dir()
    assert not ctx.gh.ran("issue", "edit")


def _settlement_worktrees(ctx, monkeypatch):
    """Real worktree removal, and one worktree each for the agent/ and the legacy cursor/ branch of issue 300."""
    monkeypatch.setattr(merge, "remove_worktree", REAL_REMOVE_WORKTREE)
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda *a: None)
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda *a: None)
    wt_root = Path(ctx.env["WT_ROOT"])
    wt_root.mkdir(exist_ok=True)
    wt_agent = wt_root / "agent-300"
    wt_grok = wt_root / "cursor-300"
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "agent/issue-300", str(wt_agent), "origin/main")
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "cursor/issue-300", str(wt_grok), "origin/main")
    return wt_agent, wt_grok


def _answer_settlement(ctx, head_branch, body):
    ctx.gh.answers["pr view"] = {"headRefName": head_branch, "body": body}
    ctx.gh.answers["issue view"] = lambda args: "OPEN\n" if "--jq" in args else {"title": "T", "body": "B", "comments": []}
    ctx.gh.answers["issue list"] = []


@pytest.mark.parametrize("head_branch", ["agent/issue-300", "cursor/issue-300"])
def test_settlement_removes_only_merged_branches_worktree(ctx, monkeypatch, head_branch):
    wt_agent, wt_grok = _settlement_worktrees(ctx, monkeypatch)
    merged_wt, other_wt = (wt_agent, wt_grok) if head_branch.startswith("agent/") else (wt_grok, wt_agent)
    (other_wt / "dirty.txt").write_text("keep me\n")

    body = "<!-- baton-task issue=300 completion=partial -->\n\nRefs #300\n"
    ctx.path("task-settle-pr-7.json").write_text(json.dumps({"pr": "7", "issue": "300"}) + "\n")
    set_branch_history(ctx, head_branch, [[rest_pr(7, head_branch, merged_at="2025-01-01T00:00:00Z", body=body)]])
    other_branch = "cursor/issue-300" if head_branch.startswith("agent/") else "agent/issue-300"
    set_branch_history(ctx, other_branch, [[]])
    _answer_settlement(ctx, head_branch, body)

    assert ctx.make().run() == 0
    assert ctx.path("task-merged-pr-7").exists()
    assert not merged_wt.exists()
    assert other_wt.is_dir() and (other_wt / "dirty.txt").read_text() == "keep me\n"


def test_open_pr_on_other_branch_prevents_settlement(ctx, monkeypatch):
    wt_agent, wt_grok = _settlement_worktrees(ctx, monkeypatch)

    body = "<!-- baton-task issue=300 completion=partial -->\n\nRefs #300\n"
    ctx.path("task-settle-pr-7.json").write_text(json.dumps({"pr": "7", "issue": "300"}) + "\n")
    set_branch_history(ctx, "cursor/issue-300", [[rest_pr(7, "cursor/issue-300", merged_at="2025-01-01T00:00:00Z", body=body)]])
    set_branch_history(ctx, "agent/issue-300", [[rest_pr(10, "agent/issue-300", state="open", merged_at=None, body=body)]])
    _answer_settlement(ctx, "cursor/issue-300", body)

    assert ctx.make().run() == 0
    assert wt_agent.is_dir() and wt_grok.is_dir()
    assert not ctx.gh.ran("issue", "edit")


def test_numberless_intent_closed_pr_retires_and_picker_runs(ctx, monkeypatch):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    head, base = "a" * 40, "b" * 40
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"
    intent_path = dev.opening_path(ctx.make(), "5")
    dev.save_opening(intent_path, {"issue": "5", "branch": "agent/issue-5", "wt": str(wt),
                                   "vendor": "codex", "model": "gpt-x", "head": head, "base": base})
    wip(ctx, n=5, ready=[issue(12)])
    ctx.gh.answers["pr list"] = []
    set_branch_history(ctx, "agent/issue-5", [[rest_pr(146, "agent/issue-5", sha=head, body="Refs #5")]])
    set_branch_history(ctx, "cursor/issue-5", [[]])

    assert ctx.make().run() == 0
    assert not intent_path.exists()
    assert released(ctx, 5)
    assert started == ["12"]


@pytest.mark.parametrize("reason", ["lookup_failed", "mismatched_head", "mismatched_author",
                                    "ambiguous_second_page", "malformed_second_page"])
def test_numberless_intent_retained_on_failed_mismatched_or_ambiguous_history(ctx, reason):
    head, base = "a" * 40, "b" * 40
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"
    intent_path = dev.opening_path(ctx.make(), "5")
    dev.save_opening(intent_path, {"issue": "5", "branch": "agent/issue-5", "wt": str(wt),
                                   "vendor": "codex", "model": "gpt-x", "head": head, "base": base})
    ctx.gh.answers["pr list"] = []
    page1 = [rest_pr(100 + i, "agent/issue-5", sha="f" * 40, body="Refs #5") for i in range(99)]
    if reason == "lookup_failed":
        set_branch_history(ctx, "agent/issue-5", [], fail=True)
    elif reason == "mismatched_head":
        set_branch_history(ctx, "agent/issue-5", [[rest_pr(146, "agent/issue-5", sha="0" * 40, body="Refs #5")]])
    elif reason == "mismatched_author":
        set_branch_history(ctx, "agent/issue-5", [[rest_pr(146, "agent/issue-5", sha=head, login="stranger", body="Refs #5")]])
    elif reason == "ambiguous_second_page":
        set_branch_history(ctx, "agent/issue-5", [
            page1 + [rest_pr(200, "agent/issue-5", sha=head, body="Refs #5")],
            [rest_pr(201, "agent/issue-5", sha=head, body="Refs #5")],
        ])
    else:
        set_branch_history(ctx, "agent/issue-5", [
            page1 + [rest_pr(200, "agent/issue-5", sha=head, body="Refs #5")],
            "not-a-page",
        ])

    assert ctx.make().run() == 0
    assert not intent_path.exists() and len(stuck_records(ctx)) == 1
    assert ready_for_human(ctx, 5)


def test_malformed_second_page_does_not_release_label(ctx, monkeypatch):
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    wip(ctx, n=5, ready=[issue(12)])
    page1 = [rest_pr(100 + i, "agent/issue-5", body="Refs #5") for i in range(100)]
    set_branch_history(ctx, "agent/issue-5", [page1, [{"bad": "entry"}]])
    set_branch_history(ctx, "cursor/issue-5", [[]])

    assert ctx.make().run() == 0
    assert not released(ctx, 5)
    assert started == ["12"]


# --- a stalled PR and a ready label that could not be written (#265) -----------------------------------------
STATES = {
    "review-pending": lambda ctx: checkpoint(ctx, pr="11"),
    "fix-push-waiting": lambda ctx: ctx.path("fix-push-waiting-11").write_text("5"),
    "slot-deferred": lambda ctx: ctx.path("slot-deferred-11").write_text("{}"),
    "ready-label-pending": lambda ctx: ctx.path("ready-label-pending-11").write_text('{"attempts": 0}'),
    "retry-record": lambda ctx: ctx.path("handoff-retry-5-11-fix_push_failed.json").write_text("{}"),
    "recovery-record": lambda ctx: ctx.path("recovery-5-11.json").write_text("{}"),
}


def ready_edits(ctx):
    return [c for c in ctx.gh.ran("pr", "edit") if "ready-for-human" in c]


def test_an_unlabelled_pr_with_no_saved_state_is_handed_off_not_logged_in_review(ctx):
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11}, in_review=False)
    assert ctx.make().next_issue() == "12"   # the handed-off PR holds no slot
    assert [c[2] for c in ready_edits(ctx)] == ["11"]
    assert "in review" not in ctx.log()
    assert "handoff pr_stalled category=3" in ctx.log()
    assert not [c for c in ctx.gh.ran("issue", "edit") if "ready-for-human" in c]


@pytest.mark.parametrize("saved", sorted(STATES))
def test_a_pr_with_saved_state_is_not_handed_off(ctx, saved):
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11}, in_review=False)
    STATES[saved](ctx)
    ctx.make().next_issue()
    assert not ready_edits(ctx)
    assert "pr_stalled" not in ctx.log()


@pytest.mark.parametrize("label", ["agent-review", "agent-fix", "ready-for-human"])
def test_a_pr_with_a_pipeline_label_is_not_handed_off(ctx, label):
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11}, labels={11: [label]}, in_review=False)
    ctx.make().next_issue()
    assert not ready_edits(ctx)


def test_a_following_tick_applies_a_pending_ready_label_and_removes_the_record(ctx):
    ctx.path("ready-label-pending-11").write_text('{"attempts": 0}')
    handoff.retry_ready_labels(ctx.make().env)
    assert [c[2] for c in ready_edits(ctx)] == ["11"]
    assert not ctx.path("ready-label-pending-11").exists()


def test_a_pending_ready_label_is_given_up_after_five_ticks_and_the_owner_is_told(ctx, monkeypatch):
    told = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": told.append(title))
    ctx.gh.fails.add("pr edit")
    ctx.path("ready-label-pending-11").write_text('{"attempts": 0}')
    runner = ctx.make().env
    for _ in range(4):
        handoff.retry_ready_labels(runner)
    assert ctx.path("ready-label-pending-11").exists() and not told
    handoff.retry_ready_labels(runner)
    assert not ctx.path("ready-label-pending-11").exists()
    assert told == ["PR #11 needs you"]


# --- an unreconcilable PR-opening record hands off and never stops the tick (#502) -------------------
OPEN_HEAD, OPEN_BASE = "a" * 40, "b" * 40


def save_record(ctx, **fields):
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"
    path = dev.opening_path(ctx.make(), "5")
    dev.save_opening(path, {"issue": "5", "branch": "agent/issue-5", "wt": str(wt), "vendor": "codex",
                            "model": "gpt-x", "head": OPEN_HEAD, "base": OPEN_BASE, **fields})
    return path


def open_pr_view(ctx, head=OPEN_HEAD):
    ctx.gh.answers["pr view"] = {
        "state": "OPEN", "headRefName": "agent/issue-5", "headRefOid": head, "baseRefName": "main",
        "isCrossRepository": False, "isDraft": False, "author": {"login": "owner"},
        "body": "<!-- baton-task issue=5 completion=partial -->\nRefs #5", "labels": []}


@pytest.fixture
def after_failed_opening(ctx, monkeypatch):
    """Issue 5 has the record, issue 12 is the next eligible item."""
    ctx.started = []
    monkeypatch.setattr(dev, "run", lambda t, n: ctx.started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    wip(ctx, n=5, ready=[issue(12)])
    ctx.gh.answers["issue view"] = {"title": "T", "body": "B", "comments": []}
    ctx.gh.answers["api repos/owner/app/issues/5/comments"] = [[]]   # the handoff reads the history first
    ctx.seen = _watch_handoffs(monkeypatch)
    return ctx


def break_head(ctx):
    path = save_record(ctx, pr="7")
    open_pr_view(ctx, head="0" * 40)
    return path


def break_worktree(ctx):
    path = save_record(ctx, pr="7")
    open_pr_view(ctx)
    return path


def break_json(ctx):
    path = save_record(ctx)
    path.write_text("{not json")
    return path


def break_branch(ctx):
    return save_record(ctx, branch=None)


def break_read(ctx):
    path = save_record(ctx)
    set_branch_history(ctx, "agent/issue-5", [], fail=True)
    return path


BREAKS = {"head": break_head, "worktree": break_worktree, "json": break_json,
          "branch": break_branch, "read": break_read}


@pytest.mark.parametrize("kind", list(BREAKS))
def test_a_failed_opening_recovery_is_set_aside_handed_off_and_the_tick_goes_on(after_failed_opening, kind):
    ctx = after_failed_opening
    path = BREAKS[kind](ctx)
    assert ctx.make().run() == 0
    assert not path.exists() and len(stuck_records(ctx)) == 1
    assert len(ready_for_human(ctx, 5)) == 1 and _reasons(ctx.seen) == ["pr_opening_unreconciled"]
    comment, = ctx.gh.ran("issue", "comment", "5")
    body = comment[comment.index("--body") + 1]
    assert stuck_records(ctx)[0].name in body and "remove ready-for-human" in body
    assert ("agent/issue-5" in body) == (kind not in ("json", "branch"))   # the branch, when the record has one
    assert ctx.started == ["12"]


def test_a_failed_label_write_still_sets_the_record_aside_and_is_never_replayed(after_failed_opening):
    ctx = after_failed_opening
    break_head(ctx)
    ctx.gh.fails.add("issue edit")
    assert ctx.make().run() == 0
    assert len(stuck_records(ctx)) == 1 and ctx.started == ["12"]
    assert len(ctx.gh.ran("issue", "comment", "5")) == 1 and len(ctx.seen["notices"]) == 1
    calls, notices = len(ctx.gh.calls), len(ctx.seen["notices"])
    assert ctx.make().run() == 0
    assert not [c for c in ctx.gh.calls[calls:] if c[:3] in (["issue", "comment", "5"], ["issue", "edit", "5"])]
    assert len(ctx.seen["notices"]) == notices and ctx.started == ["12", "12"]


def test_a_handoff_that_raises_still_sets_the_record_aside(after_failed_opening, monkeypatch):
    ctx = after_failed_opening
    break_head(ctx)
    monkeypatch.setattr(dev, "stop", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert ctx.make().run() == 0
    assert len(stuck_records(ctx)) == 1 and ctx.started == ["12"]


def test_a_failed_rename_sends_no_handoff_and_leaves_the_record_live(after_failed_opening, monkeypatch):
    ctx = after_failed_opening
    path = break_head(ctx)
    real = Path.rename

    def rename(self, target):
        if self.name.startswith("pr-opening-"):
            raise OSError("read-only")
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    assert ctx.make().run() == 0
    assert path.exists() and not stuck_records(ctx) and ctx.started == ["12"]
    assert not ctx.gh.ran("issue", "comment", "5") and not ready_for_human(ctx, 5) and not ctx.seen["notices"]


def test_a_second_set_aside_record_does_not_overwrite_the_first(after_failed_opening, monkeypatch):
    ctx = after_failed_opening
    monkeypatch.setattr(dev, "stuck_stamp", lambda: "20261203T000000Z")
    first = Path(ctx.env["STATE"]) / "pr-opening-5.json.stuck-20261203T000000Z"
    first.write_text("earlier evidence")
    break_head(ctx)
    assert ctx.make().run() == 0
    assert first.read_text() == "earlier evidence" and len(stuck_records(ctx)) == 2


def add_worktree(ctx):
    wt = Path(ctx.env["WT_ROOT"]) / "agent-5"
    Path(ctx.env["WT_ROOT"]).mkdir(exist_ok=True)
    sh(ctx.repo, "git", "worktree", "add", "-q", "-b", "agent/issue-5", str(wt), "origin/main")
    return sh(wt, "git", "rev-parse", "HEAD")


def test_a_record_with_malformed_attempts_is_handed_off_not_recovered(after_failed_opening):
    ctx = after_failed_opening
    head = add_worktree(ctx)
    path = save_record(ctx, pr="7", head=head, attempts=[None])
    open_pr_view(ctx, head=head)
    assert ctx.make().run() == 0
    assert not path.exists() and len(stuck_records(ctx)) == 1 and ready_for_human(ctx, 5)
    assert not ctx.path("pr-7-authors").exists() and not ctx.path("pr-7-contrib").exists()
    assert ctx.started == ["12"]


@pytest.mark.parametrize("extra", [{}, {"attempts": None}])
def test_a_legacy_record_without_attempts_still_recovers(after_failed_opening, extra):
    ctx = after_failed_opening
    head = add_worktree(ctx)
    path = save_record(ctx, pr="7", head=head, **extra)
    open_pr_view(ctx, head=head)
    ctx.make().pending_openings()
    assert not path.exists() and not stuck_records(ctx) and ctx.path("pr-7-authors").exists()


def test_a_non_numeric_record_name_is_skipped_and_the_tick_goes_on(after_failed_opening):
    ctx = after_failed_opening
    odd = ctx.path("pr-opening-x.json")
    odd.write_text("{}")
    assert ctx.make().run() == 0
    assert odd.exists() and not ctx.gh.ran("issue", "comment") and ctx.started == ["12"]


@pytest.mark.parametrize("name", ["pr-opening-12.json", "pr-opening-12.json.stuck-20261203T000000Z"])
def test_a_tick_does_not_start_an_issue_over_a_live_or_set_aside_record(ctx, monkeypatch, name):
    launched = []
    monkeypatch.setattr(dev, "run_dev_worker", lambda *a, **k: launched.append(a) or 80)
    monkeypatch.setattr(dev, "resume_opening", lambda t, path: 0)   # the live record stays for dev.run to see
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    ctx.gh.answers["issue list"] = lambda args: [] if ("agent-wip" in args or "claude-found" in args) else [issue(12)]
    label_history(ctx, 12, [label_event(1, "owner")])
    record = ctx.path(name)
    record.write_text('{"issue": "12"}\n')
    ctx.make().run()
    assert record.read_bytes() == b'{"issue": "12"}\n'
    assert not launched and "not started, the PR-opening record" in ctx.log()
    assert not ctx.gh.ran("pr", "create")


def open_pr_list(ctx):
    """PR 7 of issue 5 is open with no pipeline label."""
    ctx.gh.answers["pr list"] = lambda args: [] if "--label" in args else [
        {"number": 7, "headRefName": "agent/issue-5", "labels": []}]


def test_a_failed_rename_leaves_an_open_pr_without_a_second_stalled_handoff(after_failed_opening, monkeypatch):
    ctx = after_failed_opening
    break_head(ctx)
    open_pr_list(ctx)
    real = Path.rename
    monkeypatch.setattr(Path, "rename", lambda self, target: (_ for _ in ()).throw(OSError("ro"))
                        if self.name.startswith("pr-opening-") else real(self, target))
    assert ctx.make().run() == 0
    assert "pr_stalled" not in _reasons(ctx.seen) and not ctx.seen["notices"] and not ready_for_human(ctx, 5)


def test_a_failed_label_write_leaves_an_open_pr_without_a_second_stalled_handoff(after_failed_opening):
    ctx = after_failed_opening
    break_head(ctx)
    open_pr_list(ctx)
    ctx.gh.fails.add("issue edit")
    assert ctx.make().run() == 0
    assert len(stuck_records(ctx)) == 1 and _reasons(ctx.seen) == ["pr_opening_unreconciled"]
    assert len(ctx.gh.ran("issue", "comment", "5")) == 1


def test_the_handoff_names_a_pr_found_by_listing(after_failed_opening):
    ctx = after_failed_opening
    path = save_record(ctx)
    ctx.gh.answers["pr list"] = lambda args: [{"number": 7}] if "--head" in args else []
    open_pr_view(ctx, head="0" * 40)
    assert ctx.make().run() == 0
    comment, = ctx.gh.ran("issue", "comment", "5")
    assert "PR #7" in comment[comment.index("--body") + 1] and not path.exists()


def test_the_handoff_names_a_pr_found_by_history(after_failed_opening, monkeypatch):
    ctx = after_failed_opening
    path = save_record(ctx)
    ctx.gh.answers["pr list"] = []
    set_branch_history(ctx, "agent/issue-5", [[
        rest_pr(146, "agent/issue-5", merged_at="2025-01-01T00:00:00Z", sha=OPEN_HEAD, body="Refs #5")
    ]])
    monkeypatch.setattr(tick.Tick, "record_merged_settlement", lambda self, pr, issue: False)
    assert ctx.make().run() == 0
    comment, = ctx.gh.ran("issue", "comment", "5")
    assert "PR #146" in comment[comment.index("--body") + 1] and not path.exists()


@pytest.mark.parametrize("drop", ["issue", "branch"])
def test_the_handoff_keeps_the_known_pr_when_another_required_key_is_missing(after_failed_opening, drop):
    ctx = after_failed_opening
    path = save_record(ctx, pr="7")
    record = json.loads(path.read_text())
    del record[drop]
    path.write_text(json.dumps(record))
    assert ctx.make().run() == 0
    comment, = ctx.gh.ran("issue", "comment", "5")
    body = comment[comment.index("--body") + 1]
    assert "PR #7" in body and ("agent/issue-5" in body) == (drop == "issue")


def test_a_record_too_deeply_nested_to_parse_is_handed_off_and_the_tick_goes_on(after_failed_opening):
    ctx = after_failed_opening
    path = save_record(ctx)
    path.write_text("[" * 100000)
    assert ctx.make().run() == 0
    assert not path.exists() and len(stuck_records(ctx)) == 1 and ctx.started == ["12"]
    assert len(ctx.gh.ran("issue", "comment", "5")) == 1


def test_a_closed_pr_with_malformed_attempts_is_handed_off_not_deleted(after_failed_opening):
    ctx = after_failed_opening
    path = save_record(ctx, pr="7", attempts=[None])
    open_pr_view(ctx)
    ctx.gh.answers["pr view"]["state"] = "CLOSED"
    assert ctx.make().run() == 0
    assert not path.exists() and len(stuck_records(ctx)) == 1 and ready_for_human(ctx, 5)


def test_a_closed_issue_keeps_a_leftover_split_plan_file(ctx):
    """A closed issue can retire the pending retry; the runner neither reads nor deletes the file (#679)."""
    from test_inherit import leftover

    ctx.gh.answers["issue view"] = {"state": "CLOSED", "labels": []}
    t = ctx.make()
    handoff.retry_path(t.env, "12", handoff.SPEC_REVIEW_POST, "12").write_text("{}")   # damaged state still pends
    leftover(t.state, "split-plan-12", {"parent": 12, "pieces": [], "created": []})
    assert t.resume_specs() is None
    assert (t.state / "split-plan-12").exists()
    assert handoff.load_retry(t.env, "12", handoff.SPEC_REVIEW_POST) is None
