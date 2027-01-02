"""The #670 gate: a review-loop fix round answers every code-review Must fix by changing the PR or rejecting
the point with a reason. Driven through fix.fix_pr the way Review.loop calls it, with the agent double of
tests/test_fix.py, for the artifact (claude) and the reply (grok) protocol."""
import os
from pathlib import Path

import pytest
from conftest import gh_outage

from baton import design_findings, fix, handoff, session
from baton.common import Deferred
from test_fix import (   # noqa: F401  (fixtures)
    BODY, PR, _flaky_edits, _late_comment, _while_running, advised_fix, fix_worktree, grok_plan, run, section, sh,
)

SECTION = "## Must fix\n1. wrong colour\n2. missing test"
ANSWERED = "## Must fix\n1. adopted — f1.txt — recoloured\n2. rejected — ADR 0008 says so\n"
CHECKS = "## Checks to verify\n- /reader: colours\n"
CHECKS_ADOPTED = "## Must fix\n1. adopted — checks — listed\n"
CHECKS_NONE = "## Checks to verify\nnone\n"
PROTOCOLS = ["claude", "grok"]


def round_fix(run, fixer="claude", reply="", *, feedback="feedback", must_fix=SECTION, shots=False,
              design_ids=(), owner_triggered=False, round_="2", **plan):
    """Run one fix round as Review.loop does; the plan's reply goes to the protocol's own channel."""
    run.agent(plan_for(fixer, reply, **plan))
    return fix_round(run, fixer, feedback=feedback, must_fix=must_fix, shots=shots, design_ids=design_ids,
                     owner_triggered=owner_triggered, round_=round_)


def plan_for(fixer, reply, task="", commit=True, **more):
    tail = "RESULT: fixed\n"
    if fixer == "grok":
        return grok_plan(f"{reply}\n{task}{tail}", commit=commit, **more)
    return {"file": f"{reply}\n{tail}", "reply": f"{task}{tail}", "commit": commit, **more}


def fix_round(run, fixer="claude", *, feedback="feedback", must_fix=SECTION, shots=False, design_ids=(),
              owner_triggered=False, round_="2"):
    runner = fix.Runner(session.resolve(os.environ), pr=PR, round=round_)
    runner.review_round_fix, runner.must_fix, runner.screenshot_must_fix = True, must_fix, shots
    runner.design_ids = list(design_ids)
    try:
        return fix.fix_pr(runner, PR, str(run.worktree), fixer, "the reviewer agent (round 2)", feedback, "",
                          owner_triggered=owner_triggered)
    except Deferred:
        return 75


@pytest.fixture
def fed(monkeypatch):
    """The feedback each dispatch hands the fixer (after the gate added what it saves), per attempt."""
    seen = []
    for name in ("fix_pr", "reply_fix"):
        original = getattr(fix.Runner, name)

        def record(self, pr, wt, fixer, source, feedback, *args, _original=original, **kwargs):
            seen.append(feedback)
            return _original(self, pr, wt, fixer, source, feedback, *args, **kwargs)
        monkeypatch.setattr(fix.Runner, name, record)
    return seen


def handoff_text(run):
    return " ".join(c[c.index("--body") + 1] for c in run.fake_gh.calls() if c[:2] == ["pr", "comment"]
                    and c[c.index("--body") + 1].startswith("<!-- baton-handoff "))


def handoff_reasons(run):
    return [line.split()[1] for line in run.runner_log() if line.startswith("handoff ")]


def description_request(fixer, body):
    return {"request" if fixer == "grok" else "description": body}


def description_plan(fixer, checks):
    request = BODY.replace("Disabled buttons.", "Corrected description.")
    request = request.replace(CHECKS_NONE, checks)
    return description_request(fixer, request)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_checks_already_landed_in_the_description_answer_adopted_checks_with_commits(run, fixer):
    before = run.remote_head()
    reply = f"{CHECKS_ADOPTED}2. rejected — ADR 0008\n\n{CHECKS}"
    assert round_fix(run, fixer, reply, **description_plan(fixer, CHECKS)) == 0
    assert run.pushed() and run.remote_head() != before and not handoff_reasons(run)
    assert section(run.body(), "Checks to verify") == "- /reader: colours"


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("commit,deferred,description_checks,reply_checks,expected", [
    (True, False, CHECKS_NONE, CHECKS_NONE, "none"),
    (False, False, CHECKS_NONE, CHECKS_NONE, "none"),
    (True, False, CHECKS, CHECKS_NONE, "- /reader: colours"),
    (False, False, CHECKS, CHECKS_NONE, "none"),
    (False, True, CHECKS, CHECKS_NONE, "none"),
    (True, False, CHECKS, "", "- /reader: colours"),
    (False, False, CHECKS, "", "Not re-checked after the fix run."),
    (False, True, CHECKS, "", "Not re-checked after the fix run."),
], ids=["unchanged-commit", "unchanged", "restored-commit", "restored", "restored-deferred",
        "fallback-commit", "fallback", "fallback-deferred"])
def test_description_changes_do_not_answer_adopted_checks_without_effective_new_checks(
        run, fixer, commit, deferred, description_checks, reply_checks, expected, monkeypatch):
    before = run.remote_head()
    if deferred:
        clock, _ = gh_outage(monkeypatch, fix.pr_helpers, lambda args: args[:2] == ("pr", "edit")
                             and tuple(args[-2:]) == ("--body-file", "-"))
    reply = f"{CHECKS_ADOPTED}2. rejected — ADR 0008\n\n{reply_checks}"
    result = round_fix(run, fixer, reply, commit=commit, **description_plan(fixer, description_checks))
    if deferred:
        assert result == 75
        clock["now"] = 1_060
        result = fix_round(run, fixer, must_fix=None, feedback="")
    assert result == 1 and run.remote_head() == before
    assert handoff_reasons(run) == ["fix_unanswered"]
    assert "Must fix 1: adopted, but nothing changed at checks" in handoff_text(run)
    assert "Corrected description." in run.body()
    assert section(run.body(), "Checks to verify") == expected


@pytest.mark.parametrize("answer", [True, False], ids=["adopted", "missing-answer"])
def test_a_deferred_description_restores_the_gate_on_a_fresh_runner(run, monkeypatch, answer):
    clock, _ = _flaky_edits(monkeypatch)
    before = run.remote_head()
    second = "2. rejected — ADR 0008\n" if answer else ""
    reply = f"{CHECKS_ADOPTED}{second}\n{CHECKS}"
    assert round_fix(run, "grok", reply, **description_plan("grok", CHECKS)) == 75
    clock["now"] = 1_060
    assert fix_round(run, "grok", must_fix=None, feedback="") == (0 if answer else 1)
    assert len(run.agent_calls) == 1 and (run.remote_head() != before) == answer
    assert section(run.body(), "Checks to verify") == "- /reader: colours"
    assert handoff_reasons(run) == ([] if answer else ["fix_unanswered"])
    if not answer:
        assert "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer,stop_at", [
    ("claude", "description-write"),
    ("claude", "remote-read"),
    ("grok", "remote-read"),
])
def test_direct_restart_keeps_the_checks_baseline_from_before_the_description_write(
        run, monkeypatch, fixer, stop_at):
    before = run.remote_head()
    call = fix.pr_helpers.call

    def stop_after_body_edit(*args, **kwargs):
        result = call(*args, **kwargs)
        if args[:2] == ("pr", "edit") and "--body-file" in args and result.returncode == 0:
            raise KeyboardInterrupt
        return result

    def stop_before_push(wt, branch):
        raise KeyboardInterrupt

    reply = f"{CHECKS_ADOPTED}2. rejected — ADR 0008\n\n{CHECKS}"
    with monkeypatch.context() as patch:
        if stop_at == "description-write":
            patch.setattr(fix.pr_helpers, "call", stop_after_body_edit)
        else:
            patch.setattr(handoff, "observe_remote", stop_before_push)
        with pytest.raises(KeyboardInterrupt):
            round_fix(run, fixer, reply, **description_plan(fixer, CHECKS))
    assert section(run.body(), "Checks to verify") == "- /reader: colours"
    assert run.remote_head() == before
    committed = sh(run.worktree, "git", "rev-parse", "HEAD")
    assert round_fix(run, fixer, reply, commit=False) == 0
    assert run.remote_head() == committed != before and not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_every_must_fix_adopted_at_a_changed_path_or_rejected_with_a_reason_pushes(run, fixer):
    assert round_fix(run, fixer, ANSWERED) == 0
    assert run.pushed() and not run.labelled() and not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("filename,label,prefix", [
    ("enx-ui/src/components/beta/__tests__/BetaJoin.test.tsx", "BetaJoin.test.tsx", ""),
    ("beta/Beta Join #1.test.tsx", "Beta Join test", "beta/.."),
], ids=["reported-link", "spaced-label-and-encoded-path"])
def test_file_link_to_a_changed_path_pushes(run, fixer, filename, label, prefix):
    destination = (run.worktree / prefix / filename).as_uri()
    reply = f"## Must fix\n\n3. adopted — [{label}]({destination}#L423-L426) — Wait for the claimed program text.\n"
    before = run.remote_head()
    assert round_fix(run, fixer, reply, must_fix="## Must fix\n3. missing test", script=filename) == 0
    assert run.pushed() and run.remote_head() != before and not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("location", ["unchanged", "outside", "sibling-prefix", "parent-segment"])
def test_file_link_requires_a_changed_destination_inside_the_worktree(run, fixer, location):
    destination = {
        "unchanged": run.worktree / "a.txt",
        "outside": run.root / "outside" / "f1.txt",
        "sibling-prefix": run.worktree.with_name(f"{run.worktree.name}-sibling") / "f1.txt",
        "parent-segment": run.worktree / ".." / "outside" / "f1.txt",
    }[location]
    reply = (f"## Must fix\n1. adopted — [See f1.txt for the edit]({destination.as_uri()}#L1) — recoloured\n"
             "2. rejected — ADR 0008 says so\n")
    run.watch_pushes()
    assert round_fix(run, fixer, reply) == 1
    assert not run.pushed() and not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"]
    assert "Must fix 1" in handoff_text(run)


UNANSWERED = {
    "path not changed": "## Must fix\n1. adopted — other.txt — recoloured\n2. rejected — ADR 0008\n",
    "no named place": "## Must fix\n1. adopted — fixed it\n2. rejected — ADR 0008\n",
    "missing line": "## Must fix\n2. rejected — ADR 0008\n",
    "duplicated line": "## Must fix\n1. rejected — a\n1. rejected — b\n2. rejected — ADR 0008\n",
    "rejected blank": "## Must fix\n1. rejected —\n2. rejected — ADR 0008\n",
    "description unchanged": "## Must fix\n1. adopted — PR description — reworded\n2. rejected — ADR 0008\n",
    "task unchanged": "## Must fix\n1. adopted — TASK: — relation\n2. rejected — ADR 0008\n",
    "checks not given": "## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n",
}


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("reply", UNANSWERED.values(), ids=UNANSWERED.keys())
def test_an_unanswered_must_fix_hands_off_without_pushing_even_after_a_commit(run, fixer, reply):
    assert round_fix(run, fixer, reply) == 1
    assert not run.pushed() and run.labelled() and handoff_reasons(run) == ["fix_unanswered"]
    text = handoff_text(run)
    assert text.startswith("<!-- baton-handoff reason=fix_unanswered")
    assert "Must fix 1" in text and "Must fix 2" not in text


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_relation_only_task_write_answers_adopted_task_and_no_edit_does_not(run, fixer):
    reply = "## Must fix\n1. adopted — TASK: — relation\n2. rejected — ADR 0008\n"
    assert round_fix(run, fixer, reply, task="TASK: complete\n", commit=False) == 0
    assert "completion=complete" in run.body() and not handoff_reasons(run)
    assert round_fix(run, fixer, reply) == 1 and handoff_reasons(run) == ["fix_unanswered"]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_checks_only_edit_answers_adopted_checks_and_no_edit_does_not(run, fixer):
    reply = "## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n"
    assert round_fix(run, fixer, f"{reply}\n{CHECKS}", commit=False) == 0
    assert section(run.body(), "Checks to verify") == "- /reader: colours" and not handoff_reasons(run)
    assert round_fix(run, fixer, reply) == 1 and handoff_reasons(run) == ["fix_unanswered"]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_rejection_only_round_with_no_change_advances_without_a_handoff(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply, commit=False) == 0
    assert not run.labelled() and not handoff_reasons(run) and len(run.agent_calls) == 1


EVIDENCE = "## Must fix\n1. adopted — already on head at 6ca8970\n2. adopted — ran stat: inode 1234\n"


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_no_change_round_answering_adopted_with_evidence_advances_without_a_handoff(run, fixer):
    run.watch_pushes()
    assert round_fix(run, fixer, EVIDENCE, commit=False) == 0
    assert not run.push_attempts() and not run.labelled() and not handoff_reasons(run) and len(run.agent_calls) == 1


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("reply", ["## Must fix\n1. adopted — on head\n2. adopted\n", "## Must fix\n1. adopted — on head\n"],
                         ids=["bare adopted", "missing answer"])
def test_a_no_change_round_with_a_bare_or_missing_answer_still_goes_through_recovery(run, fixer, reply):
    run.watch_pushes()
    assert round_fix(run, fixer, reply, commit=False) == 1
    assert not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"] and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_with_a_commit_keeps_the_strict_rule_for_an_adopted_line_at_an_unchanged_path(run, fixer):
    reply = "## Must fix\n1. adopted — f1.txt — recoloured\n2. adopted — other.txt — already there\n"
    run.watch_pushes()
    assert round_fix(run, fixer, reply) == 1
    assert not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"] and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_that_edited_the_task_keeps_the_strict_rule(run, fixer):
    reply = "## Must fix\n1. adopted — TASK: — relation\n2. adopted — already on head\n"
    assert round_fix(run, fixer, reply, task="TASK: complete\n", commit=False) == 1
    assert handoff_reasons(run) == ["fix_unanswered"] and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_with_a_screenshot_must_fix_still_hands_off_on_adopted_evidence(run, fixer):
    assert round_fix(run, fixer, EVIDENCE, commit=False, shots=True) == 1 and handoff_reasons(run) == ["fix_no_commit"]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_rejection_only_round_with_commits_verifies_and_pushes_them(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply) == 0 and run.pushed()


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_must_fix_keeps_the_no_commit_handling_of_a_rejection_only_round(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply, commit=False, shots=True) == 1 and handoff_reasons(run) == ["fix_no_commit"]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_the_gate_skips_owner_and_screenshot_only_rounds(run, fixer):
    unanswered = UNANSWERED["path not changed"]
    assert round_fix(run, fixer, unanswered, owner_triggered=True) == 0
    assert round_fix(run, fixer, unanswered, must_fix="") == 0
    assert round_fix(run, fixer, unanswered, must_fix=None) == 0
    assert not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_verification_repair_that_restores_the_cited_path_makes_the_number_unanswered(run, fixer, monkeypatch):
    def repair(self, wt, *args, **kwargs):   # a repair that undoes the fix in a new commit
        sh(wt, "git", "revert", "--no-edit", "HEAD")
        return 0, "", 1
    monkeypatch.setattr(fix.Runner, "verify", repair)
    assert round_fix(run, fixer, ANSWERED) == 1
    assert not run.pushed() and handoff_reasons(run) == ["fix_unanswered"] and "Must fix 1" in handoff_text(run)


# --- a deferred checks write (FIX_CHECKS continuation) ---------------------------------------

@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_deferred_checks_write_resumes_into_re_review_only_when_every_number_is_answered(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    reply = f"## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 0
    assert section(run.body(), "Checks to verify") == "- /reader: colours" and len(run.agent_calls) == 1
    assert not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_resume_with_a_missing_answer_lands_the_checks_then_recovers_naming_the_number(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    reply = f"## Must fix\n1. adopted — checks — listed\n\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 1
    assert section(run.body(), "Checks to verify") == "- /reader: colours"
    assert handoff_reasons(run) == ["fix_unanswered"] and "Must fix 2" in handoff_text(run) and len(run.agent_calls) == 1


# --- a gate retry -----------------------------------------------------------------------------

def grant_retry(advised, reason="answer the missing item"):
    advised.advice = [{"action": "retry_step", "reason": reason, "evidence": ["Decision point: fix_no_commit"]}]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_prompt_lists_the_unanswered_numbers_and_the_full_section(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer) == 0
    first, retry = fed
    assert SECTION in first and "Must fix 2" not in first
    assert SECTION in retry and "Must fix 2" in retry and "Must fix 1" not in retry
    assert not handoff_text(advised_fix)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_an_unanswered_retry_spends_the_no_commit_budget_for_a_remaining_screenshot_item(advised_fix, fixer):
    grant_retry(advised_fix)
    advised_fix.advice.append({"action": "handoff", "reason": "owner", "evidence": ["Decision point: fix_no_commit"]})
    advised_fix.watch_pushes()
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer, shots=True) == 1
    assert handoff_reasons(advised_fix) == ["fix_no_commit"]
    assert len(advised_fix.agent_calls) == 2
    assert advised_fix.advice_calls[1][1] == ("handoff",)
    assert advised_fix.labelled() and not advised_fix.push_attempts()


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_after_a_resume_with_empty_feedback_still_carries_the_full_section(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer, feedback="") == 0
    assert all(SECTION in feedback for feedback in fed)


def test_an_advisor_that_picks_another_vendor_still_gets_the_saved_section(advised_fix, fed):
    advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "other", "evidence": ["Decision point: fix_no_commit"]}]
    advised_fix.agent(plan_for("claude", "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for("codex", "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, "claude", feedback="") == 0
    assert [call[0] for call in advised_fix.agent_calls] == ["claude", "codex"]
    assert SECTION in fed[1] and "Must fix 2" in fed[1]


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("description", [False, True], ids=["checks-write", "description-write"])
def test_a_retry_that_repeats_adopted_checks_without_new_checks_passes_without_a_rewrite(advised_fix, fixer, description, fed):
    grant_retry(advised_fix)
    first = f"{CHECKS_ADOPTED}\n{CHECKS}"
    retry = f"{CHECKS_ADOPTED}2. rejected — ADR 0008\n"
    request = description_plan(fixer, CHECKS) if description else {}
    advised_fix.agent(plan_for(fixer, first, commit=False, **request), plan_for(fixer, retry, commit=False))
    assert fix_round(advised_fix, fixer, design_ids=("D1",)) == 0
    edits = [c for c in advised_fix.fake_gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]
    assert len(edits) == 1 and not advised_fix.labelled()
    assert "Must fix 2: no answer line" in fed[1] and "Must fix 1:" not in fed[1]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_handoff_decision_dispatches_nothing_more(advised_fix, fixer):
    advised_fix.advice = [{"action": "handoff", "reason": "owner", "evidence": ["Decision point: fix_no_commit"]}]
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False))
    assert fix_round(advised_fix, fixer) == 1
    assert len(advised_fix.agent_calls) == 1 and advised_fix.labelled()


DESIGN_FEEDBACK = "## Open design findings\nD1.1. checks 1 — gap\nD1.2. checks 2 — pad"


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_does_not_ask_again_for_a_design_id_the_first_attempt_answered(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    first = "## Must fix\n1. rejected — the ADR\n\n## Design findings\nD1.1. rejected — brand spacing\nD1.2. rejected — grid\n"
    advised_fix.agent(plan_for(fixer, first, commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer, feedback=DESIGN_FEEDBACK, design_ids=["D1.1", "D1.2"]) == 0
    assert "Open design findings" in fed[0] and "Open design findings" not in fed[1]
    posted = [c for c in advised_fix.comments() if "Design findings" in c]
    assert len(posted) == 1 and design_findings.current_answers(posted).keys() == {"D1.1", "D1.2"}


def test_a_code_and_a_screenshot_item_numbered_alike_are_told_apart(run):
    reply = "## Must fix\n1. rejected — the code ADR\n2. rejected — the test\n"
    assert round_fix(run, "claude", reply, commit=False, shots=False) == 0
    only_shot = "## Must fix\n2. rejected — the test\n"
    assert round_fix(run, "claude", only_shot, commit=False) == 1 and "Must fix 1" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_answer_under_its_own_heading_neither_answers_nor_duplicates_a_code_number(run, fixer):
    shot = "## Screenshot Must fix\n1. adopted — checks — reshot\n2. rejected — fine\n"
    assert round_fix(run, fixer, f"## Must fix\n2. rejected — the test\n\n{shot}", shots=True) == 1
    assert "Must fix 1" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_answer_under_its_own_heading_does_not_duplicate_a_code_number(run, fixer):
    shot = "## Screenshot Must fix\n1. rejected — fine\n"
    assert round_fix(run, fixer, f"{ANSWERED}\n{shot}", shots=True) == 0 and run.pushed()


def test_the_reply_prompt_keeps_screenshot_answers_out_of_the_must_fix_section():
    text = (Path(fix.__file__).parent.parent / "bin" / "partials" / "fix-reply.md").read_text()
    assert "`## Screenshot Must fix`" in text


def _owner_branch(run, monkeypatch, *, body, issue=""):
    """Switch the worktree and fake PR to a non-agent owner branch with BODY."""
    sh(run.worktree, "git", "checkout", "-q", "-b", "owner-branch")
    sh(run.worktree, "git", "push", "-q", "-u", "origin", "owner-branch")
    run.fake_gh.set(body=body, headRefName="owner-branch")
    monkeypatch.setenv("ISSUE", issue)
    return sh(run.root / "origin.git", "git", "rev-parse", "owner-branch")


EVIDENCE_SECTION = (
    "## Must fix\n"
    "1. [behaviour] fix teardown\n"
    "2. [evidence] Run it again on the new teardown and report the result\n"
)
TEST_RESULT_SECTION = (
    "## Must fix\n"
    "1. [behaviour] fix instructions\n"
    "2. [test] show that the test fails on a page without the instructions and passes on the real one\n"
)
ISSUELESS_BODY = "## What changed\nDisabled buttons.\n\n## Checks to verify\nnone\n"


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("evidence_line", [
    "2. adopted — ran <hook> e2e/sidepanel-word-highlight.spec.ts on the new teardown: 4 passed (28.4s)\n",
    "2. adopted — ran the PR description check: 4 passed\n",
], ids=["command-result", "mentions-pr-description"])
def test_evidence_item_inline_result_pushes_with_commits(run, fixer, evidence_line):
    before = run.remote_head()
    reply = f"## Must fix\n1. adopted — f1.txt — updated teardown\n{evidence_line}"
    assert round_fix(run, fixer, reply, must_fix=EVIDENCE_SECTION) == 0
    assert run.pushed() and run.remote_head() != before and not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("second", ["2. adopted\n", "", "2. adopted — ran a\n2. adopted — ran b\n"],
                         ids=["bare", "missing", "duplicate"])
def test_invalid_evidence_answers_stay_unanswered_without_pushing(run, fixer, second):
    run.watch_pushes()
    reply = f"## Must fix\n1. adopted — f1.txt — updated teardown\n{second}"
    assert round_fix(run, fixer, reply, must_fix=EVIDENCE_SECTION) == 1
    assert not run.pushed() and not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"]
    assert "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_non_evidence_result_item_original_reply_keeps_commit_unpushed(run, fixer):
    run.watch_pushes()
    reply = ("## Must fix\n1. adopted — f1.txt — fixed instructions\n"
             "2. adopted — e2e/page.spec.ts — failed without instructions, passed on real page\n")
    assert round_fix(run, fixer, reply, must_fix=TEST_RESULT_SECTION) == 1
    assert not run.pushed() and not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"]
    assert "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_non_evidence_result_item_publishes_description_and_pushes_commit(run, fixer):
    before = run.remote_head()
    updated = BODY.replace(
        "Disabled buttons.",
        "Disabled buttons.\n\nRan `pytest e2e/page.spec.ts`: failed without instructions, passed on the real page.",
    )
    reply = ("## Must fix\n1. adopted — f1.txt — fixed instructions\n"
             "2. adopted — PR description — recorded command and fail/pass results\n")
    assert round_fix(run, fixer, reply, must_fix=TEST_RESULT_SECTION, **description_request(fixer, updated)) == 0
    assert run.pushed() and run.remote_head() != before and not handoff_reasons(run)
    assert "failed without instructions, passed on the real page" in run.body()


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("commit,where", [
    (True, "PR description"),
    (False, "PR description"),
    (True, "PR description, f1.txt"),
], ids=["with-commit", "description-only", "with-changed-file"])
@pytest.mark.parametrize("kind", ["test", "evidence"])
def test_claimed_description_edit_that_was_discarded_stays_unanswered(run, fixer, commit, where, kind, monkeypatch):
    before = _owner_branch(run, monkeypatch, body=ISSUELESS_BODY)
    run.watch_pushes()
    must_fix = f"## Must fix\n1. [{kind}] run check and report result\n"
    reply = f"## Must fix\n1. adopted — {where} — recorded result\n"
    updated = f"{ISSUELESS_BODY}\nRan check: passed.\n"
    assert round_fix(run, fixer, reply, must_fix=must_fix, commit=commit, **description_request(fixer, updated)) == 1
    assert sh(run.root / "origin.git", "git", "rev-parse", "owner-branch") == before
    assert not run.push_attempts() and handoff_reasons(run) == ["fix_unanswered"]
    assert "Must fix 1: adopted, but nothing changed at description" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_issueless_pr_rejected_result_line_lets_verified_commit_push(run, fixer, monkeypatch):
    before = _owner_branch(run, monkeypatch, body=ISSUELESS_BODY)
    reply = ("## Must fix\n1. adopted — f1.txt — fixed instructions\n"
             "2. rejected — PR has no linked issue so the description cannot be edited; "
             "ran pytest e2e/page.spec.ts: failed without instructions, passed on the real page\n")
    assert round_fix(run, fixer, reply, must_fix=TEST_RESULT_SECTION) == 0
    pushed = sh(run.root / "origin.git", "git", "rev-parse", "owner-branch")
    assert pushed == sh(run.worktree, "git", "rev-parse", "HEAD") != before
    assert not handoff_reasons(run)


def test_shared_partial_and_gate_rule_agree_on_result_only_and_relation_precheck():
    partial = (Path(fix.__file__).parent.parent / "bin" / "partials" / "fix-reply.md").read_text()
    from baton import fix_gate
    for text in (partial, fix_gate.RULE, fix_gate.retry_notice([(1, "no answer line")])):
        assert "N. adopted — PR description — <summary>" in text
        assert "[evidence]" in text
        assert "pr_contract.relation" in text
        assert "N. rejected — <reason>" in text


def test_rendered_stdout_prompt_points_to_current_description_for_body_only_issue_relation(run, monkeypatch):
    from baton import pr_contract
    body = "Refs #419\n\n## What changed\nDisabled buttons.\n\n## Checks to verify\nnone\n"
    before = _owner_branch(run, monkeypatch, body=body, issue="419")
    updated = body.replace("Disabled buttons.", "Disabled buttons.\n\nRan pytest: failed then passed.")
    reply = ("## Must fix\n1. adopted — f1.txt — fixed instructions\n"
             "2. adopted — PR description — recorded command and fail/pass results\n")
    assert round_fix(run, "grok", reply, must_fix=TEST_RESULT_SECTION, request=updated) == 0
    prompt = run.prompts[0]
    feedback_files = list(Path(os.environ["CTX"]).glob(f"pr-{PR}-grok-fix-*.md"))
    assert len(feedback_files) == 1
    assert "<pr-description>\nRefs #419" in feedback_files[0].read_text()
    assert f"the `<pr-description>` block of `{feedback_files[0]}`" in prompt and "owner-branch" in prompt
    assert f"pr-{PR}-body.md` is only where a replacement is written" in prompt and "pr_contract.relation" in prompt
    assert pr_contract.relation({"body": body, "headRefName": "owner-branch"}) == ("419", "partial")
    assert "Ran pytest: failed then passed." in run.body()
    assert sh(run.root / "origin.git", "git", "rev-parse", "owner-branch") != before
    assert not handoff_reasons(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_resume_from_a_no_change_snapshot_accepts_adopted_evidence(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.watch_pushes()
    reply = f"{EVIDENCE}\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    monkeypatch.setattr(fix.Runner, "run_meta_write", lambda *args, **kwargs: "refused")
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 0
    assert not handoff_reasons(run) and not run.push_attempts()


# --- E2E gate notice before a gate retry (#1244) ----------------------------------------------

PARTIAL_ANSWER = "## Must fix\n1. adopted — f1.txt — recoloured\n"
STALE_FAILURE = "stale snapshot: the state changed before acting"


@pytest.fixture
def gated_advised_fix(advised_fix):
    """advised_fix with a passing gate hook and a complete task PR so record_gate posts the notice."""
    advised_fix.verify_gate_script("E2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed)")
    advised_fix.fake_gh.set(
        issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts --repeat-each=15\n"}},
        body=BODY.replace("completion=partial", "completion=complete"),
    )
    return advised_fix


@pytest.mark.parametrize(("action", "expected"), [
    ("retry_step", ["claude", "claude"]),
    ("retry_step_other_vendor", ["claude", "codex"]),
])
def test_an_advised_retry_starts_after_the_runners_own_gate_comment(gated_advised_fix, action, expected):
    gated_advised_fix.advice = [{"action": action, "reason": "answer item 2", "evidence": ["Decision point: fix_no_commit"]}]
    gated_advised_fix.agent(plan_for("claude", PARTIAL_ANSWER, commit=True),
                            plan_for(expected[1], ANSWERED, commit=False))
    assert fix_round(gated_advised_fix, "claude") == 0
    assert [call[0] for call in gated_advised_fix.agent_calls] == expected
    assert any(c.startswith("<!-- baton-e2e-gate -->") for c in gated_advised_fix.comments())
    assert not gated_advised_fix.labelled()


def test_a_gate_comment_retry_resumes_after_vendor_deferral(gated_advised_fix, monkeypatch):
    from baton import pick
    real_choose, deferred = pick.choose, []

    def defer_once(*args, **kwargs):
        if not deferred:
            deferred.append(True)
            raise Deferred("codex", "quota exhausted")
        return real_choose(*args, **kwargs)
    monkeypatch.setattr(pick, "choose", defer_once)
    gated_advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "other", "evidence": ["Decision point: fix_no_commit"]}]
    gated_advised_fix.agent(plan_for("claude", PARTIAL_ANSWER, commit=True),
                            plan_for("codex", ANSWERED, commit=False))
    assert fix_round(gated_advised_fix, "claude") == 75
    assert len(deferred) == 1 and len(gated_advised_fix.agent_calls) == 1 and not gated_advised_fix.labelled()
    assert fix_round(gated_advised_fix, "claude") == 0
    assert [call[0] for call in gated_advised_fix.agent_calls] == ["claude", "codex"]
    assert len(gated_advised_fix.advice_calls) == 1 and not gated_advised_fix.labelled()


@pytest.mark.parametrize("beside", ["nothing", "owner_comment", "matching_owner_comment_while_hidden"])
def test_a_late_gate_comment_during_revalidation_dispatches_unless_owner_commented(gated_advised_fix, monkeypatch, beside):
    from baton import advisor
    owner_url = f"https://github.com/owner/app/pull/{PR}#issuecomment-999"
    visible = []
    _late_comment(
        monkeypatch, visible,
        hide=lambda c: c["body"].startswith("<!-- baton-e2e-gate -->") and c.get("url") != owner_url,
    )

    def advise(cfg, key, snapshot, actions, **_):
        if beside != "matching_owner_comment_while_hidden":
            visible.append(True)
        if beside == "owner_comment":
            gated_advised_fix.fake_gh.set(comments=[
                *gated_advised_fix.fake_gh.pr.get("comments", []),
                {"author": {"login": "o"}, "body": "wait, rethink this", "createdAt": "2026-11-29T10:00:00Z"},
            ])
        elif beside == "matching_owner_comment_while_hidden":
            runner_notice = next(c["body"] for c in gated_advised_fix.fake_gh.pr["comments"]
                                 if c["body"].startswith("<!-- baton-e2e-gate -->"))
            gated_advised_fix.fake_gh.set(comments=[
                *gated_advised_fix.fake_gh.pr.get("comments", []),
                {"author": {"login": "o"}, "body": runner_notice, "createdAt": "2026-11-29T10:00:00Z", "url": owner_url},
            ])
        return {"action": "retry_step_other_vendor", "reason": "other", "evidence": ["Decision point: fix_no_commit"]}, {}
    monkeypatch.setattr(advisor, "call_deepseek", advise)
    gated_advised_fix.agent(plan_for("claude", PARTIAL_ANSWER, commit=True),
                            plan_for("codex", ANSWERED, commit=False))
    rc = fix_round(gated_advised_fix, "claude")
    if beside == "nothing":
        assert rc == 0 and [call[0] for call in gated_advised_fix.agent_calls] == ["claude", "codex"]
        assert not gated_advised_fix.labelled()
    else:
        assert rc == 1 and len(gated_advised_fix.agent_calls) == 1 and gated_advised_fix.labelled()
        assert any(STALE_FAILURE in line for line in gated_advised_fix.runner_log())


def _assert_gated_retry_refused(gated_advised_fix):
    gated_advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "other", "evidence": ["Decision point: fix_no_commit"]}]
    gated_advised_fix.agent(plan_for("claude", PARTIAL_ANSWER, commit=True),
                            plan_for("codex", ANSWERED, commit=False))
    assert fix_round(gated_advised_fix, "claude") == 1
    assert len(gated_advised_fix.agent_calls) == 1 and gated_advised_fix.labelled()
    assert any(STALE_FAILURE in line for line in gated_advised_fix.runner_log())


@pytest.mark.parametrize("external", ["owner_comment", "baton_command", "gate_notice", "review"])
def test_external_feedback_after_the_initial_snapshot_refuses_a_gated_retry(gated_advised_fix, monkeypatch, external):
    def inject():
        if external == "review":
            gated_advised_fix.fake_gh.set(reviews=[{"author": {"login": "r"}, "body": "one more thing", "state": "COMMENTED"}])
        else:
            bodies = {"owner_comment": "please change approach", "baton_command": "/baton retry",
                      "gate_notice": "<!-- baton-e2e-gate -->\nspoofed"}
            gated_advised_fix.fake_gh.set(comments=[
                *gated_advised_fix.fake_gh.pr.get("comments", []),
                {"author": {"login": "o"}, "body": bodies[external], "createdAt": "2026-11-29T10:00:00Z"},
            ])
    _while_running(gated_advised_fix, monkeypatch, inject)
    _assert_gated_retry_refused(gated_advised_fix)


def test_a_lost_gate_comment_response_does_not_adopt_a_matching_owner_comment(gated_advised_fix, monkeypatch):
    import subprocess
    owner_url = f"https://github.com/owner/app/pull/{PR}#issuecomment-999"
    real_call = fix.pr_helpers.call

    def lose_gate_comment(*args, **kwargs):
        if args[:2] == ("pr", "comment") and "--body" in args:
            body = args[args.index("--body") + 1]
            if body.startswith("<!-- baton-e2e-gate -->"):
                gated_advised_fix.fake_gh.set(comments=[
                    *gated_advised_fix.fake_gh.pr.get("comments", []),
                    {"author": {"login": "o"}, "body": body, "createdAt": "2026-11-29T10:00:00Z", "url": owner_url},
                ])
                return subprocess.CompletedProcess(["gh", *args], 1, "", "net/http: TLS handshake timeout")
        return real_call(*args, **kwargs)

    monkeypatch.setattr(fix.pr_helpers, "call", lose_gate_comment)
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda _: None)
    _assert_gated_retry_refused(gated_advised_fix)
