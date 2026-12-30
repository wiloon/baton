"""Every terminal hand-off posts its reason on the issue or PR it labels (#391)."""
from conftest import runner_log
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from baton import handoff, session
from baton.config import Advisor

ISSUE_ACTION = "Check the reason above; remove `ready-for-human` when baton should pick this up again."
PR_ACTION = ("Check the reason above; to have baton take this PR again, add `agent-review` (review) "
             "or `agent-fix` (fix).")


class Hooks:
    def task(self, *args):
        pass


@pytest.fixture
def notes(gh, monkeypatch):
    sent = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append(text))
    return sent


def perform(reason="auto_merge_off", *, kind="pr", text="auto-merge is off", **kwargs):
    return handoff.perform(session.resolve(), reason, kind=kind, number="7", title="needs you",
                           text=text, hooks=Hooks(), **kwargs)


def writes(gh):
    """The history read, comment and label calls, in order."""
    out = []
    for call in gh.calls():
        if call[0] == "api" and call[1].endswith("/issues/7/comments"):
            out.append("history")
        elif call[1] == "comment":
            out.append(f"{call[0]} comment")
        elif call[1] == "edit" and "ready-for-human" in call:
            out.append(f"{call[0]} label")
    return out


def posted(gh):
    return [call[call.index("--body") + 1] for call in gh.calls() if call[1] == "comment"]


def log():
    return runner_log(session.resolve().dirs.logs)


def row(body, login="owner", field="author"):
    return {field: {"login": login}, "body": body}


@pytest.mark.parametrize("kind,reason,category,action", [
    ("issue", "dev_blocked", 4, ISSUE_ACTION),
    ("pr", "auto_merge_off", 4, PR_ACTION),
    ("issue", "spec_adr_merge_failed", 3,
     "resolve and merge the ADR PR, then remove `ready-for-human`."),
])
def test_a_handoff_comments_its_reason_before_the_label_swap(gh, notes, kind, reason, category, action):
    assert perform(reason, kind=kind, text="Something stopped.").handed_off
    assert writes(gh) == ["history", f"{kind} comment", f"{kind} label"]
    [body] = posted(gh)
    lines = body.split("\n")
    assert lines[0] == f"<!-- baton-handoff reason={reason} -->"
    assert f"`{reason}` (category {category})" in body and "Something stopped." in body
    assert lines[-1] == f"Next: {action}"
    assert notes == [f"Something stopped. Reason {reason} (category {category})."]


def _stub_live_advisor(monkeypatch, reason, one_way_door=""):
    decision = handoff.advisor.Decision("handoff", reason=reason, advised="handoff",
                                        called=True, backend="deepseek", one_way_door=one_way_door)
    monkeypatch.setattr(handoff.advisor, "enabled", lambda env: True)
    monkeypatch.setattr(handoff.advisor, "settings", lambda env: Advisor(env_file=None, mode="live"))
    monkeypatch.setattr(handoff.advisor, "advise", lambda *a, **k: decision)


def test_the_comment_carries_the_advisor_note(gh, notes, monkeypatch):
    _stub_live_advisor(monkeypatch, "needs a product decision")
    assert perform("review_limit").handed_off
    [body] = posted(gh)
    assert "Advisor (DeepSeek) chose handoff: needs a product decision" in body


def test_a_failed_comment_post_still_labels_and_notifies(gh, notes):
    gh.fail("comment")
    assert perform().handed_off
    assert writes(gh) == ["history", "pr comment", "pr label"] and len(notes) == 1
    assert "#7: could not post the hand-off comment" in log()


def test_an_unreadable_history_posts_nothing_and_still_hands_off(gh, notes):
    gh.fail("comments")
    assert perform().handed_off
    assert writes(gh) == ["history", "pr label"] and len(notes) == 1
    assert "#7: could not read the comments, so no hand-off comment was posted" in log()


def test_a_replayed_handoff_does_not_repeat_its_comment(gh, notes):
    gh.set(comments=[row(f"earlier {i}") for i in range(100)])
    perform()
    perform()   # its comment is now alone on the second page
    assert writes(gh) == ["history", "pr comment", "pr label", "history", "pr label"]
    assert len(gh.pr["comments"]) == 101 and len(notes) == 2


@pytest.mark.parametrize("change", ["why", "author", "reason", "whitespace"])
def test_a_comment_that_is_not_this_handoff_does_not_suppress_it(gh, notes, change):
    perform()
    [first] = posted(gh)
    if change == "author":
        gh.set(comments=[row(first, "someone")])
    elif change == "reason":
        gh.set(comments=[row(first.replace("reason=auto_merge_off", "reason=manual_checks"))])
    elif change == "whitespace":
        gh.set(comments=[row(first + " ")])
    perform(text="another why" if change == "why" else "auto-merge is off")
    assert len(posted(gh)) == 2


@pytest.mark.parametrize("payload", [
    "{}", "[{}]", "[[{}]]", '[[{"body": 42, "user": {"login": "owner"}}]]',
    '[[{"body": "comment", "user": {}}]]',
])
def test_malformed_history_posts_nothing_and_still_hands_off(gh, notes, monkeypatch, payload):
    real = handoff.pr_helpers.call

    def malformed(*args, input=None, limit=None, kill=False):
        if args[:1] == ("api",) and str(args[1]).endswith("/comments"):
            return CompletedProcess(["gh", *args], 0, payload, "")
        return real(*args, input=input, limit=limit, kill=kill)

    monkeypatch.setattr(handoff.pr_helpers, "call", malformed)
    assert perform().handed_off
    assert writes(gh) == ["pr label"] and len(notes) == 1
    assert "#7: could not read the comments, so no hand-off comment was posted" in log()


def test_a_lost_comment_response_on_a_full_page_is_not_posted_twice(gh, notes, monkeypatch):
    monkeypatch.setattr(handoff.pr_helpers, "sleep", lambda *_: None)
    gh.set(comments=[row(f"earlier {i}") for i in range(100)])
    real = handoff.pr_helpers.call

    def write_then_lose(*args, input=None, limit=None, kill=False):
        result = real(*args, input=input, limit=limit, kill=kill)
        if args[:2] == ("pr", "comment"):
            return CompletedProcess(["gh", *args], 1, "", "connection reset by peer")
        return result

    monkeypatch.setattr(handoff.pr_helpers, "call", write_then_lose)
    assert perform().handed_off
    assert writes(gh) == ["history", "pr comment", "history", "pr label"]
    assert len(gh.pr["comments"]) == 101 and len(notes) == 1


@pytest.mark.parametrize("existing_login", ["owner", "someone"])
def test_an_older_copy_does_not_confirm_a_failed_comment_post(gh, notes, monkeypatch, existing_login):
    perform()
    [body] = posted(gh)
    gh.set(comments=[row(body, existing_login), row("A newer comment")])
    monkeypatch.setattr(handoff.pr_helpers, "sleep", lambda *_: None)
    real = handoff.pr_helpers.call
    failed = False

    def lose_first_attempt(*args, input=None, limit=None, kill=False):
        nonlocal failed
        if args[:2] == ("pr", "comment") and not failed:
            failed = True
            gh.set(comments=gh.pr["comments"] + [row(body, "someone")])
            return CompletedProcess(["gh", *args], 1, "", "connection reset by peer")
        return real(*args, input=input, limit=limit, kill=kill)

    monkeypatch.setattr(handoff.pr_helpers, "call", lose_first_attempt)
    assert perform().handed_off
    assert len(gh.pr["comments"]) == 4 and gh.pr["comments"][-1]["author"]["login"] == "owner"


def test_host_paths_and_long_text_are_sanitized_under_an_unchanged_marker(gh, notes):
    env = session.resolve()
    paths = [str(env.home / "secret.txt"), f"{env.dirs.scratch}/reply.md", f"{env.dirs.worktrees}/agent-7",
             f"{env.dirs.state}/handoff-retry.json", f"{env.dirs.logs}/run.log", f"{env.dirs.clone}/a.py"]
    why = "Failed at " + " and ".join(paths) + " " + "x" * 3000 + " THE-END"
    perform(text=why)
    [body] = posted(gh)
    assert body.split("\n")[0] == "<!-- baton-handoff reason=auto_merge_off -->"
    for root in (env.home, env.dirs.scratch, env.dirs.worktrees, env.dirs.state, env.dirs.logs, env.dirs.clone):
        assert str(root) not in body
    assert "[runner path]/reply.md" in body
    assert "[truncated]" in body and "THE-END" not in body and len(body) < 2000
    assert why in notes[0]   # the notification is unchanged


def test_secrets_stay_out_of_the_comment(gh, notes):
    token = "ghp_" + "a" * 36
    perform(text=f"gh said {token}")
    [body] = posted(gh)
    assert token not in body and "[redacted]" in body


def exhaust(monkeypatch, **kwargs):
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    call = dict(kind="issue", text="Could not read the ADR PR.", transient=True,
                continuation={"step": "discovery"}, **kwargs)
    results = [perform("spec_pending_adr_read_failed", **call)]
    for delay in handoff.DELAYS:
        results.append(perform("spec_pending_adr_read_failed", **{**call, "resume": True}))   # not due
        clock["now"] += delay
        results.append(perform("spec_pending_adr_read_failed", **{**call, "resume": True}))
    return results, lambda: perform("spec_pending_adr_read_failed", **call)


def test_deferrals_and_retries_post_nothing_and_exhaustion_comments_before_the_swap(gh, notes, monkeypatch):
    results, final = exhaust(monkeypatch)
    assert [r.action for r in results] == [handoff.DEFER, handoff.DEFER, handoff.RETRY,
                                           handoff.DEFER, handoff.RETRY]
    assert writes(gh) == []
    assert final().handed_off
    assert writes(gh) == ["history", "issue comment", "issue label"]
    assert posted(gh)[0].startswith("<!-- baton-handoff reason=spec_pending_adr_read_failed -->\n")


def test_exhaustion_runs_the_callers_comment_instead_of_its_own(gh, notes, monkeypatch):
    def explain():
        handoff.pr_helpers.gh("issue", "comment", "7", "--body", "explained")

    _, final = exhaust(monkeypatch, before_labels=explain)
    assert final().handed_off
    assert writes(gh) == ["issue comment", "issue label"] and posted(gh) == ["explained"]


def test_a_fallback_result_posts_nothing(gh, notes):
    result = perform("review_limit", fallback=True)
    assert not result.handed_off and gh.calls() == [] and notes == []


def test_exhaustion_with_fallback_posts_nothing(gh, notes, monkeypatch):
    results, final = exhaust(monkeypatch, fallback=True)
    assert [r.action for r in results] == [handoff.DEFER, handoff.DEFER, handoff.RETRY,
                                           handoff.DEFER, handoff.RETRY]
    result = final()
    assert result.action == handoff.HANDOFF and not result.handed_off
    assert writes(gh) == [] and notes == [] and gh.calls() == []


# --- the marker records the head it was handed off at (#874) -----------------------------------

HEAD = "a" * 40


def first_line(gh):
    [body] = posted(gh)
    return body.split("\n")[0]


def test_a_handoff_given_a_head_records_it_in_the_marker(gh, notes):
    perform("owner_review_paths", head=HEAD)
    assert first_line(gh) == f"<!-- baton-handoff reason=owner_review_paths head={HEAD} -->"


def test_a_handoff_without_a_head_keeps_the_plain_marker(gh, notes):
    perform("owner_review_paths")
    assert first_line(gh) == "<!-- baton-handoff reason=owner_review_paths -->"


def written_body(gh, head=""):
    perform("owner_review_paths", head=head)
    return posted(gh)[0]


@pytest.mark.parametrize("field", ["user", "author"])
def test_the_parser_reads_back_what_the_writer_wrote(gh, notes, field):
    found = handoff.handed_off_marker([row(written_body(gh, HEAD), field=field)], "owner")
    assert (found.reason, found.head) == ("owner_review_paths", HEAD)


@pytest.fixture
def bound_handoff():
    body = f"{handoff.marker_line('owner_review_paths', HEAD)}\nOriginal explanation"
    routing = dict(repo="owner/app", pr="7", owner="owner", reason="owner_review_paths", head=HEAD)
    binding = dict(repo=routing["repo"], number=routing["pr"], kind="pr", reason=routing["reason"],
                   head=HEAD, author=routing["owner"], digest=handoff.body_digest(body), comment_ids=[1])
    return body, routing, binding


@pytest.mark.parametrize("field", ["user", "author"])
def test_bound_notice_requires_the_unchanged_comment_outside_its_boundary(bound_handoff, field):
    body, routing, binding = bound_handoff
    earlier = dict(row(body, field=field), id=1)
    posted = dict(earlier, id=2)
    comments = [earlier, posted]
    assert handoff.bound_comment(comments, binding, "owner") == posted
    assert handoff.bound_notice(comments, binding, **routing) == posted
    assert handoff.bound_notice([earlier, dict(posted, body=body + " edited")], binding, **routing) is None
    assert handoff.bound_comment([*comments, dict(posted, id=3)], binding, "owner") is None


@pytest.mark.parametrize("bad_rows", [None, {}, [None], [{}], [{"id": True}], [{"id": 0}], [{"id": 2}]])
def test_bound_comment_rejects_malformed_history(bound_handoff, bad_rows):
    body, routing, binding = bound_handoff
    comments = [dict(row(body), id=2), *bad_rows] if isinstance(bad_rows, list) else bad_rows
    assert handoff.bound_comment(comments, binding, "owner") is None
    assert handoff.bound_notice(comments, binding, **routing) is None


@pytest.mark.parametrize("bad_binding", [None, [], {}, {"comment_ids": [1, 1]}, {"digest": "bad"}])
def test_bound_comment_rejects_malformed_binding(bound_handoff, bad_binding):
    body, routing, binding = bound_handoff
    if bad_binding:
        bad_binding = {**binding, **bad_binding}
    comments = [dict(row(body), id=2)]
    assert handoff.bound_comment(comments, bad_binding, "owner") is None
    assert handoff.bound_notice(comments, bad_binding, **routing) is None


@pytest.mark.parametrize("history", ["new", "already posted", "unreadable"])
def test_post_body_binds_only_a_new_post(gh, history):
    body = "A handoff notice"
    gh.set(comments=[dict(row(body if history == "already posted" else "Earlier"), id=42)])
    if history == "unreadable":
        gh.fail("comments")
    bound = []

    def before_post(ids):
        assert not posted(gh)
        bound.append(ids)

    assert handoff.post_body(session.resolve(), "7", body, before_post=before_post) is (history != "unreadable")
    assert bound == ([[42]] if history == "new" else [])
    assert posted(gh) == ([body] if history == "new" else [])


def test_a_marker_without_a_head_hides_an_older_one_with_a_head(gh, notes):
    older = row(written_body(gh, HEAD))
    newer = row("<!-- baton-handoff reason=fix_run_failed -->\nHanded to the owner.")
    found = handoff.handed_off_marker([older, newer], "owner")
    assert (found.reason, found.head) == ("fix_run_failed", "")


def test_the_latest_marker_wins():
    other = "b" * 40
    comments = [row(f"<!-- baton-handoff reason=owner_review_paths head={h} -->\ntext") for h in (HEAD, other)]
    assert handoff.handed_off_marker(comments, "owner").head == other


@pytest.mark.parametrize("body,login", [
    (f"<!-- baton-handoff reason=owner_review_paths head={HEAD} -->\nx", "stranger"),       # another login
    (f"Note\n<!-- baton-handoff reason=owner_review_paths head={HEAD} -->", "owner"),       # not the first line
    (f"<!-- baton​-handoff reason=owner_review_paths head={HEAD} -->\nx", "owner"),    # defanged
    (f"<!-- baton-handoff reason=owner_review_paths head={'A' * 40} -->\nx", "owner"),      # upper-case hex
    (f"<!-- baton-handoff reason=owner_review_paths head={'a' * 39} -->\nx", "owner"),      # short head
    (f"<!-- baton-handoff reason=owner_review_paths head={HEAD} extra -->\nx", "owner"),    # trailing text
    (" <!-- baton-handoff reason=owner_review_paths -->\nx", "owner"),                       # leading space
    ("<!-- baton-handoff reason=Owner-Paths -->\nx", "owner"),                               # reason shape
    (f"<!-- baton-handoff reason=owner_review_paths head={HEAD} --> tail\nx", "owner"),     # text after
])
def test_the_parser_ignores_a_marker_that_is_not_exactly_pipeline_written(body, login):
    assert handoff.handed_off_marker([row(body, login)], "owner") is None


def test_a_forged_newer_marker_does_not_hide_the_real_one(gh, notes):
    real = row(written_body(gh, HEAD))
    forged = row("<!-- baton-handoff reason=dev_blocked -->\nx", "stranger")
    assert handoff.handed_off_marker([real, forged], "owner").head == HEAD


def test_the_parser_finds_nothing_in_no_comments():
    assert handoff.handed_off_marker([], "owner") is None


# --- structured actionable handoff sections (#1215) -------------------------------------------


def _reason_block(body):
    """The reason paragraph(s) between the header line and the final `Next:` line."""
    blocks = body.split("\n\n")
    return "\n\n".join(blocks[1:-1])


def test_sections_fit_ordinary_budget_preserving_blocker_and_next_step_before_long_evidence(gh, notes):
    env = session.resolve()
    token = "ghp_" + "b" * 36
    sections = handoff.Sections(
        blocker=f"Release blocked by {env.home}/secret.txt and {token}",
        next_step="Publish the missing package and remove `ready-for-human`.",
        evidence="E " * 1200 + "TAIL-EVIDENCE",
    )
    assert perform("closing_check_handoff", kind="issue", text="fallback", sections=sections).handed_off
    [body] = posted(gh)
    reason = _reason_block(body)
    assert body.split("\n")[0] == "<!-- baton-handoff reason=closing_check_handoff -->"
    assert len(reason) <= handoff.COMMENT_CAP
    assert reason.index("Blocker:") < reason.index("Next step:") < reason.index("Evidence:")
    assert "Release blocked by [runner path]/secret.txt and [redacted]" in reason
    assert "Publish the missing package and remove `ready-for-human`." in reason
    assert str(env.home) not in body and token not in body
    assert "TAIL-EVIDENCE" not in reason and reason.endswith(" … [truncated]")


def test_sections_reserve_up_to_40_percent_independently_for_each_actionable_field(gh, notes):
    env = session.resolve()
    sections = handoff.Sections(
        blocker="B" * 1000,
        next_step="N" * 1000,
        evidence="E" * 1000,
    )
    fitted = handoff.fit_sections(env, sections, handoff.COMMENT_CAP)
    assert len(fitted) <= handoff.COMMENT_CAP
    blocker_block, next_block, evidence_block = fitted.split("\n\n")
    assert blocker_block.startswith("Blocker: ") and blocker_block.endswith(" … [truncated]")
    assert next_block.startswith("Next step: ") and next_block.endswith(" … [truncated]")
    assert evidence_block.startswith("Evidence: ") and evidence_block.endswith(" … [truncated]")
    assert len(blocker_block) <= handoff.COMMENT_CAP * 40 // 100
    assert len(next_block) <= handoff.COMMENT_CAP * 40 // 100


def test_sections_give_unused_actionable_reservation_to_evidence(gh, notes):
    env = session.resolve()
    sections = handoff.Sections(blocker="Short blocker.", next_step="Short step.", evidence="E" * 1500)
    fitted = handoff.fit_sections(env, sections, handoff.COMMENT_CAP)
    _, _, evidence_block = fitted.split("\n\n")
    assert len(fitted) <= handoff.COMMENT_CAP
    assert len(evidence_block) > 1300


def _one_way_door_sections(gh, monkeypatch, sections):
    _stub_live_advisor(monkeypatch, "needs owner", one_way_door="issue #7 is labelled security")
    assert perform("closing_check_handoff", kind="issue", text="", sections=sections).handed_off
    [body] = posted(gh)
    before_door, after_door = body.split("\n\nOne-way door: ", 1)
    question = "\n\n".join(before_door.split("\n\n")[1:])
    assert len(question) <= handoff.QUESTION_CAP
    return question.split("\n\n"), after_door


def test_sections_fit_one_way_door_question_budget_and_keep_door_details(gh, notes, monkeypatch):
    sections = handoff.Sections(blocker="B" * 500, next_step="N" * 500, evidence="E" * 1200)
    (blocker_block, next_block, evidence_block), after_door = _one_way_door_sections(gh, monkeypatch, sections)
    assert len(blocker_block) <= handoff.QUESTION_CAP * 40 // 100
    assert len(next_block) <= handoff.QUESTION_CAP * 40 // 100
    assert blocker_block.startswith("Blocker: ") and next_block.startswith("Next step: ")
    assert evidence_block.startswith("Evidence: ")
    assert "issue #7 is labelled security." in after_door and "Options: handoff." in after_door


def _one_way_door_fenced_blocker(gh, monkeypatch, blocker):
    sections = handoff.Sections(
        blocker=blocker,
        next_step="Confirm the fix and remove `ready-for-human`.",
        evidence="Parent: https://github.com/owner/app/issues/7",
    )
    return _one_way_door_sections(gh, monkeypatch, sections)


def test_sections_close_truncated_fenced_code_blocks_within_budget(gh, notes, monkeypatch):
    fenced_blocker = "Failing diff:\n```python\n" + "x = 1\n" * 120 + "```"
    (blocker_block, next_block, evidence_block), after_door = _one_way_door_fenced_blocker(
        gh, monkeypatch, fenced_blocker)
    assert len(blocker_block) <= handoff.QUESTION_CAP * 40 // 100
    assert blocker_block.count("```") == 2
    assert blocker_block.endswith("\n```\n… [truncated]")
    assert next_block == "Next step: Confirm the fix and remove `ready-for-human`."
    assert "https://github.com/owner/app/issues/7" in evidence_block
    assert "Options: handoff." in after_door


def test_sections_keep_truncation_notice_on_own_line_after_closing_fence(gh, notes, monkeypatch):
    limit = handoff.QUESTION_CAP * 40 // 100
    keep = limit - len(handoff.TRUNCATED)
    code_len = keep - len("Blocker:\n```python\n") - len("\n```")
    fenced_blocker = f"```python\n{'x' * code_len}\n```\nTrailing detail that forces truncation."
    (blocker_block, _, _), _ = _one_way_door_fenced_blocker(gh, monkeypatch, fenced_blocker)
    assert len(blocker_block) <= limit
    assert handoff._open_fence(blocker_block) is None
    assert blocker_block.endswith("\n```\n… [truncated]")


def test_sections_truncate_long_tilde_fence_without_looping(gh, notes, monkeypatch):
    limit = handoff.QUESTION_CAP * 40 // 100
    lead = "a" * (100 - len("Blocker:\n") - 1)
    fenced_blocker = f"{lead}\n{'~' * 100}\n{'x' * 200}"
    (blocker_block, next_block, _), _ = _one_way_door_fenced_blocker(gh, monkeypatch, fenced_blocker)
    assert len(blocker_block) <= limit
    assert handoff._open_fence(blocker_block) is None
    assert blocker_block.endswith(f"\n{handoff.TRUNCATED.lstrip()}")
    assert next_block == "Next step: Confirm the fix and remove `ready-for-human`."


