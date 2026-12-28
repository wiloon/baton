"""Owner comment commands `/baton review` and `/baton fix <text>` on a held task PR (#697), driven through
Tick.work over a stateful fake GitHub, and the handoff text that names them."""
import json
import subprocess

import pytest

from baton import tick
from test_tick import ctx, env  # noqa: F401  (fixtures)

PR = "11"
BRANCH = "cursor/issue-297"   # the branch of the `worktree` fixture
MARK = "<!-- baton​-command id={}"


class Hub:
    """One PR's comments, events and labels behind the fake `gh` of the tick fixtures; every edit and
    every posted comment lands in the state a later tick reads."""

    def __init__(self, ctx, monkeypatch):
        self.ctx, self.clock, self.next_id = ctx, 0, 100
        self.prs = {PR: {"branch": BRANCH, "author": "owner", "draft": False, "cross": False,
                         "labels": {"ready-for-human"}}}
        self.comments, self.events = {PR: []}, {PR: []}
        self.edit_failures, self.comment_failures, self.edits = [], [], []
        self.event(PR, "labeled", "ready-for-human")
        answers = ctx.gh.answers
        answers["pr list"] = self.listing
        answers["pr view"] = self.view
        answers["pr edit"] = self.edit
        answers["pr comment"] = self.post
        answers["issue list"] = lambda args: ([{"number": 297, "labels": [{"name": "P0"}]}] if "P0" in args and self.p0 else [])
        self.p0 = False
        for number in (PR,):
            answers[f"api repos/owner/app/issues/{number}/comments"] = lambda args: [self.comments[PR]]
            answers[f"api repos/owner/app/issues/{number}/events?per_page=100"] = lambda args: [self.events[PR]]
            answers[f"api repos/owner/app/pulls/{number}/reviews"] = [[]]
            answers[f"api repos/owner/app/pulls/{number}/comments"] = [[]]
        monkeypatch.setattr(tick.vendors, "seed_authors", lambda *args: 0)
        monkeypatch.setattr(tick.vendors, "seed_contrib", lambda *args: [])
        monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: "codex")
        self.fixes, self.written = [], []

        def recording(*args, **kwargs):
            self.written.append((args[:2], kwargs.get("backoff")))
            return ctx.gh(*args, **kwargs)
        monkeypatch.setattr(tick.pr_helpers, "gh", recording)
        monkeypatch.setattr(tick.Tick, "fix_pr", lambda t, *a, **k: self.fixes.append(a) or 0)

    def stamp(self):
        self.clock += 1
        return f"2026-12-01T10:{self.clock:02d}:00Z"

    def event(self, pr, event, label):
        self.next_id += 1
        self.events[pr].append({"id": self.next_id, "event": event, "label": {"name": label}, "created_at": self.stamp()})

    def say(self, body, login="owner", pr=PR):
        self.next_id += 1
        self.comments[pr].append({"id": self.next_id, "user": {"login": login}, "body": body, "created_at": self.stamp()})
        return self.next_id

    def pr(self, pr=PR):
        data = self.prs[pr]
        return {"number": int(pr), "headRefName": data["branch"], "author": {"login": data["author"]}, "state": "OPEN",
                "isDraft": data["draft"], "isCrossRepository": data["cross"], "body": "Refs #297",
                "labels": [{"name": name} for name in sorted(data["labels"])]}

    def listing(self, args):
        label = args[args.index("--label") + 1] if "--label" in args else ""
        return [self.pr(pr) for pr, data in self.prs.items() if not label or label in data["labels"]]

    def view(self, args):
        if "--jq" in args:
            return self.prs[args[2]]["branch"]
        return self.pr(args[2])

    def edit(self, args):
        if self.edit_failures:
            return self.edit_failures.pop(0)
        added = [args[i + 1] for i, arg in enumerate(args) if arg == "--add-label"]
        removed = [args[i + 1] for i, arg in enumerate(args) if arg == "--remove-label"]
        labels = self.prs[args[2]]["labels"]
        labels.difference_update(removed)
        labels.update(added)
        if "ready-for-human" in added:
            self.event(args[2], "labeled", "ready-for-human")
        if added:   # the review picker's own removal of agent-review is not a command
            self.edits.append((added, removed))
        return ""

    def post(self, args):
        if self.comment_failures:
            return self.comment_failures.pop(0)
        self.say(args[args.index("--body") + 1], pr=args[2])
        return ""

    def replies(self, pr=PR):
        return [c["body"] for c in self.comments[pr] if c["body"].startswith("<!-- baton​-command")]

    def labels(self, pr=PR):
        return self.prs[pr]["labels"]


@pytest.fixture
def hub(ctx, monkeypatch):
    return Hub(ctx, monkeypatch)


def work(ctx):
    return ctx.make().work()


def failure(code="HTTP 502"):
    return subprocess.CompletedProcess([], 1, "", code)


def test_review_command_hands_the_pr_back_and_the_picker_takes_it(ctx, hub):
    ctx.path(f"merge-dormant-{PR}.json").write_text("{}")
    cid = hub.say("/baton review")
    work(ctx)
    assert hub.edits == [(["agent-review"], ["ready-for-human", "agent-fix"])]
    reply, = hub.replies()
    assert reply.startswith(MARK.format(cid)) and "`agent-review` added, `ready-for-human` removed" in reply
    (args, kw), = ctx.loops
    assert args[0] == PR   # pick_review reached the real review_item for the PR


def test_fix_command_labels_the_pr_and_its_text_reaches_the_fixer(ctx, hub):
    cid = hub.say("/baton fix please rename X")
    work(ctx)
    assert hub.edits[0] == (["agent-fix"], ["ready-for-human", "agent-review"])
    assert hub.replies()[0].startswith(MARK.format(cid))
    (_, _, _, _, feedback, *_), = hub.fixes
    assert "please rename X" in feedback
    assert "nothing to fix" not in " ".join(c[0] for c in ctx.gh.ran("api"))


def test_fix_command_reaches_the_fixer_through_the_p0_pass_too(ctx, hub):
    hub.p0 = True
    hub.say("/baton fix please rename X")
    work(ctx)
    (_, _, _, _, feedback, *_), = hub.fixes
    assert "please rename X" in feedback
    assert "P0" in " ".join(" ".join(c) for c in ctx.gh.ran("issue", "list"))


@pytest.mark.parametrize("body", ["/baton fix", "/baton fix   ", "/baton frobnicate", "/baton"])
def test_invalid_commands_get_one_usage_reply_and_change_nothing(ctx, hub, body):
    cid = hub.say(body)
    work(ctx)
    work(ctx)
    reply, = hub.replies()
    assert reply.startswith(MARK.format(cid)) and "/baton review" in reply and "/baton fix <text>" in reply
    assert not hub.edits and hub.labels() == {"ready-for-human"}


def test_a_command_from_anyone_else_is_ignored_quietly(ctx, hub):
    hub.say("/baton review", login="stranger")
    work(ctx)
    assert not hub.edits and not hub.replies()


@pytest.mark.parametrize("change", [{"draft": True}, {"cross": True}, {"author": "stranger"}, {"branch": "feature/x"}])
def test_a_command_on_a_pr_baton_does_not_hold_changes_nothing_and_says_why(ctx, hub, change):
    hub.prs[PR].update(change)
    hub.say("/baton review")
    work(ctx)
    work(ctx)
    reply, = hub.replies()
    assert reply.startswith("<!-- baton​-command") and "Not applied" in reply
    assert not hub.edits and hub.labels() == {"ready-for-human"}


def test_a_pr_that_became_a_draft_before_the_edit_is_left_alone(ctx, hub):
    hub.say("/baton review")
    listed = hub.listing

    def listing_then_draft(args):
        found = listed(args)
        hub.prs[PR]["draft"] = True   # the read that follows discovery sees a draft
        return found
    ctx.gh.answers["pr list"] = listing_then_draft
    work(ctx)
    reply, = hub.replies()
    assert "draft" in reply and not hub.edits


def test_two_ticks_and_a_new_tick_act_and_reply_once(ctx, hub):
    hub.say("/baton review")
    work(ctx)
    work(ctx)
    hub.prs[PR]["labels"].add("ready-for-human")   # held again, but with no new command
    hub.event(PR, "labeled", "ready-for-human")
    ctx.make().work()
    assert len(hub.edits) == 1 and len(hub.replies()) == 1


def test_a_command_older_than_the_latest_handoff_is_ignored(ctx, hub):
    hub.say("/baton review")   # answered an earlier handoff; no handoff comment exists at all
    hub.event(PR, "unlabeled", "ready-for-human")
    hub.event(PR, "labeled", "ready-for-human")
    work(ctx)
    assert not hub.edits and not hub.replies()


def test_only_the_newest_command_acts_and_the_older_one_never_does(ctx, hub):
    older = hub.say("/baton review")
    newer = hub.say("/baton fix x")
    hub.edit_failures.append(failure())
    work(ctx)
    reply, = hub.replies()
    assert reply.startswith(MARK.format(newer)) and f"#{older}" in reply and "not applied" in reply.lower()
    work(ctx)
    work(ctx)
    assert not hub.edits and len(hub.replies()) == 1


def test_a_transient_edit_failure_is_one_attempt_and_is_not_applied_later(ctx, hub):
    hub.say("/baton review")
    hub.edit_failures.append(failure())
    work(ctx)
    assert len(ctx.gh.ran("pr", "edit")) == 1
    reply, = hub.replies()
    assert "Not applied" in reply and "again" in reply
    work(ctx)
    assert len(ctx.gh.ran("pr", "edit")) == 1 and not hub.edits and len(hub.replies()) == 1


def test_the_label_edit_and_every_reply_are_single_attempts(ctx, hub):
    hub.say("/baton review")
    hub.say("/baton frobnicate")
    work(ctx)
    writes = [backoff for args, backoff in hub.written if args[:2] in (("pr", "edit"), ("pr", "comment")) and backoff is not None]
    assert writes == [(), (), ()]   # the edit and the two replies; no other write passes a backoff


def test_a_failed_reply_after_a_successful_edit_is_logged_and_not_retried(ctx, hub):
    hub.say("/baton review")
    hub.comment_failures.append(failure())
    work(ctx)
    assert len(hub.edits) == 1 and not hub.replies() and "reply to command" in ctx.log()
    work(ctx)
    assert len(hub.edits) == 1 and not hub.replies()


def test_saved_fix_feedback_blocks_a_fix_command_but_not_a_review_command(ctx, hub):
    ctx.path(f"owner-fix-feedback-{PR}").write_text(json.dumps({"owner": "old", "findings": ""}))
    cid = hub.say("/baton fix x")
    work(ctx)
    reply, = hub.replies()
    assert reply.startswith(MARK.format(cid)) and "saved feedback" in reply
    assert not hub.edits and hub.labels() == {"ready-for-human"}
    hub.say("/baton review")
    work(ctx)
    assert hub.edits == [(["agent-review"], ["ready-for-human", "agent-fix"])]


def test_a_pr_with_saved_state_is_skipped(ctx, hub):
    ctx.path(f"review-pending-{PR}").write_text("{}")
    hub.say("/baton review")
    ctx.make().owner_commands()
    assert not hub.edits and not hub.replies()


def test_unreadable_comments_skip_the_pr_this_tick(ctx, hub):
    hub.say("/baton review")
    ctx.gh.fails.add(f"api repos/owner/app/issues/{PR}/comments")
    ctx.make().owner_commands()
    assert not hub.edits and not hub.replies()


# --- the handoff text (rule 11) ------------------------------------------------------------------------------
def handoff_text(ctx, hub):
    t = ctx.make()
    t.hand_off_stalled({"297"}, [hub.pr()], set())
    comment, = [c for c in hub.comments[PR] if "baton-handoff" in c["body"]]
    return comment["body"]


def stalled(hub):
    hub.prs[PR]["labels"].clear()


def test_the_handoff_of_a_held_task_pr_names_both_commands(ctx, hub):
    stalled(hub)
    text = handoff_text(ctx, hub)
    assert "`/baton review`" in text and "`/baton fix <text>`" in text


@pytest.mark.parametrize("change", [{"draft": True}, {"branch": "feature/x"}, {"author": "stranger"}])
def test_the_handoff_keeps_the_label_text_for_other_prs(ctx, hub, change):
    stalled(hub)
    hub.prs[PR].update(change)
    pr = hub.pr()
    hub.prs[PR]["branch"] = change.get("branch", BRANCH)
    ctx.make().hand_off_stalled({"297"}, [{**pr, "headRefName": BRANCH}], set())
    text, = [c["body"] for c in hub.comments[PR] if "baton-handoff" in c["body"]]
    assert "add `agent-review`" in text and "/baton" not in text


def test_the_handoff_keeps_the_label_text_when_the_pr_cannot_be_read(ctx, hub):
    stalled(hub)
    ctx.gh.fails.add("pr view")
    text = handoff_text(ctx, hub)
    assert "add `agent-review`" in text and "/baton" not in text
