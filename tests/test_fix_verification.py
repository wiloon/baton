"""The fix step: verification with repair runs, and the screenshot review (#50).

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

import json
import os
from pathlib import Path
import stat
import subprocess

import pytest

from conftest import FULL
from baton import fix, session
from test_fix import (  # noqa: F401  (fixtures)
    BIN, BODY, CHECKED, EXEC, PR, advance_main, assert_writer_base, commit_script, env_ctx, fix_worktree,
    forget_writer_record, move_main, refused, run, scratch_file, section, sh,
)


# --- verification with repair runs (tests/verify.sh) --------------------------------------------

def test_a_failing_check_gets_a_repair_run_by_the_same_vendor(run):
    run.verify_script("lint broke", "pass")
    run.agent({"commit": True})
    (run.worktree / "b.txt").write_text("b\n")
    sh(run.worktree, "git", "add", "-A")
    sh(run.worktree, "git", "commit", "-q", "-m", "feature")
    out = run.verify()
    assert (out["rc"], out["rounds"]) == (0, 1)
    assert run.agent_calls[-1][:3] == ("claude", "fix", f"pr-{PR}-verify-fix-1")


def test_a_repair_run_gets_the_failure_in_its_prompt_and_writes_its_reply_in_scratch(run):
    # #38: Claude's shell could not read the ctx dir, and guard.sh denies writes there.
    run.verify_script("e2e timeout in {{REPLY_FILE}} spec", "pass")
    run.agent({"commit": True})
    assert run.verify()["rc"] == 0
    prompt, output = run.prompts[-1], run.agent_calls[-1][3]
    assert "<failure>\ne2e timeout in {{REPLY_FILE}} spec\n</failure>" in prompt   # data stays data
    assert output == str(scratch_file(f"verify-fix-pr-{PR}.md"))
    assert f"to {output} with the Write tool" in prompt


@pytest.mark.parametrize("vendor, shared", [("claude", True), ("codex", False)])
def test_the_repair_prompt_carries_the_shell_denial_rules_for_claude_only(run, vendor, shared):
    """#463: one copy of the shared instructions for Claude; the other vendors keep the plain rule."""
    run.verify_script("lint broke", "pass")
    run.agent({"commit": True})
    assert run.verify(vendor)["rc"] == 0
    prompt = run.prompts[-1]
    assert prompt.count("A command refused for its form") == (1 if shared else 0)
    assert ("Don't infer the runner from habit" in prompt) is shared
    assert "{{>" not in prompt and "{{SHELL" not in prompt
    assert "with the Read tool, not the shell" in prompt
    assert ("baton guard:" in prompt) is shared
    assert shared or "one command per call" in prompt


def test_the_pr_fix_prompt_has_the_shared_shell_rules_and_keeps_the_forbidden_list(run):
    run.agent({"file": "## Must fix\nnone\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0
    prompt = run.prompts[-1]
    assert prompt.count("A command refused for its form") == 1 and "Don't infer the runner from habit" in prompt
    assert "A denied call is final" not in prompt
    assert "git tags, pushing to main, force pushes, `gh pr merge`, `gh api`, kubectl, ssh, deploy tasks" in prompt
    assert "{{>" not in prompt


def test_a_long_failure_reaches_the_prompt_as_its_tail():
    text = "head\n" + "x" * fix.FAILURE_PROMPT_CAP + "\nthe error"
    excerpt = fix.failure_excerpt(text)
    assert excerpt.endswith("\nthe error") and "head" not in excerpt and "see the failure file" in excerpt
    assert fix.failure_excerpt("short") == "short"


def gate_body(section="e2e/a.spec.ts --repeat-each=15"):
    return {"419": {"body": f"Goal\n\n## E2E gate\n{section}\n"}}


def test_the_issue_gate_reaches_verification_and_its_result_is_posted(run):
    run.verify_gate_script("E2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed)")
    run.fake_gh.set(issues=gate_body(), body=BODY.replace("completion=partial", "completion=complete"))
    out = run.verify()
    assert out["rc"] == 0
    assert run.gate_env() == "e2e/a.spec.ts --repeat-each=15"
    assert any(c[:2] == ["pr", "comment"] and "E2E gate passed" in c[c.index("--body") + 1]
               and "<!-- baton-e2e-gate -->" in c[c.index("--body") + 1] for c in run.fake_gh.calls())


def test_a_partial_slice_does_not_run_the_issues_gate(run):
    run.verify_gate_script("")
    run.fake_gh.set(issues=gate_body())
    assert run.verify()["rc"] == 0
    assert run.gate_env() == ""


def test_no_gate_means_no_gate_and_no_comment(run):
    run.verify_gate_script("")
    run.fake_gh.set(issues={"419": {"body": "Goal"}})
    assert run.verify()["rc"] == 0
    assert run.gate_env() == ""
    assert not any(c[:2] == ["pr", "comment"] for c in run.fake_gh.calls())


def test_an_invalid_gate_stops_without_a_repair_run(run):
    run.verify_gate_script("")
    run.fake_gh.set(issues=gate_body("e2e/a.spec.ts; rm -rf /"), body=BODY.replace("completion=partial", "completion=complete"))
    out = run.verify()
    assert out["rc"] == 1 and "E2E gate" in out["failure"]
    assert run.agent_calls == [] and not run.gate_ran()


def test_verification_gets_the_repositorys_hooks_and_ci_command(run):
    script = run.bin / "verify.sh"
    script.write_text(f'#!/bin/sh\nprintf "%s|%s|%s|%s" "$VERIFY_HOOK" "$GATE_HOOK" "$CI_COMMAND" "$2" > "{run.root}/hook-env"\n'
                      'echo "Verification passed"\n')
    script.chmod(0o755)
    assert run.verify()["rc"] == 0
    verify_hook, gate_hook, ci, base = (run.root / "hook-env").read_text().split("|")
    assert verify_hook.endswith("/hooks/verify.sh") and gate_hook.endswith("/hooks/gate.sh")
    assert ci == f"task ci:changed BASE={base}"


def test_verification_run_by_the_runner_writes_its_summary_to_the_shared_root_on_the_completion_date(run, monkeypatch):
    """The real bin/verify.sh under the Runner's child environment, finishing after midnight."""
    (run.bin / "verify.sh").unlink(missing_ok=True)
    (run.bin / "verify.sh").symlink_to(BIN / "verify.sh")
    fake = run.root / "fakebin"
    fake.mkdir()
    ran = run.root / "checks-ran"
    (fake / "date").write_text(
        f'#!/bin/sh\n[ "$1" = +%s ] && exec /usr/bin/date +%s\n'
        f'if [ -e {ran} ]; then at="2026-12-06 00:00:01"; else at="2026-12-05 23:59:59"; fi\n'
        'exec /usr/bin/date -d "$at" "$@"\n')
    (fake / "date").chmod(0o755)
    hook = FULL.parent / "hooks" / "verify.sh"       # the repository's verify hook of the test configuration
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\ntouch {ran}\n')
    hook.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    passed = []
    real = fix.session.run_process

    def spy(argv, *args, **kwargs):
        passed.append(kwargs.get("env") or {})
        return real(argv, *args, **kwargs)
    monkeypatch.setattr(fix.session, "run_process", spy)
    assert run.verify()["rc"] == 0
    [given] = [child for child in passed if "RUNNER_LOGS" in child]     # the shared root travels to verify.sh
    assert given["RUNNER_LOGS"]
    shared = Path(given["RUNNER_LOGS"])
    assert " verify tag=pr-" in (shared / "runner-2026-12-06.log").read_text()
    assert not (shared / "runner-2026-12-05.log").exists() or " verify tag=" not in (shared / "runner-2026-12-05.log").read_text()
    assert len(list(Path(given["LOGS"]).glob("*-verify-0.log"))) == 1


def test_verification_gives_up_after_the_configured_repairs(run):
    run.verify_script("still broken")
    run.agent({"commit": True}, {"commit": True})
    out = run.verify()
    assert (out["rc"], out["rounds"]) == (1, 2) and "still broken" in out["failure"]
    assert len(run.agent_calls) == 2
    assert "verify failed (repair 2 of 2 in this call)" in " ".join(run.runner_log())


def test_a_repair_with_no_commit_is_checked_again_and_passes(run):
    run.verify_script("node 24.22.2 missing", "pass")
    run.agent({"commit": False})
    out = run.verify()
    assert (out["rc"], out["rounds"]) == (0, 1)
    assert len(run.agent_calls) == 1


def test_repairs_with_no_commit_stay_bounded_and_end_with_the_newest_failure(run):
    run.verify_script("first failure", "second failure", "third failure")
    run.agent({"commit": False}, {"commit": False})
    out = run.verify()
    assert (out["rc"], out["rounds"]) == (1, 2)
    assert out["failure"] == "third failure"
    assert len(run.agent_calls) == 2


def test_only_a_repair_with_a_new_commit_is_recorded_as_a_ci_fix(run, monkeypatch):
    events = []
    monkeypatch.setattr(fix.telemetry.Telemetry, "task", lambda self, kind, *args: events.append(kind))
    run.verify_script("first", "second", "pass")
    run.agent({"commit": False}, {"commit": True})
    assert run.verify()["rc"] == 0
    assert events.count("ci_fix") == 1


def test_a_repair_that_reports_failure_ends_verification(run):
    run.verify_script("broken")
    run.agent({"commit": False, "outcome": "RESULT: failed no idea"})
    out = run.verify()
    assert (out["rc"], out["rounds"], out["failure"]) == (1, 1, "broken")
    assert len(run.agent_calls) == 1


def test_a_repair_that_leaves_a_dirty_tree_ends_verification(run):
    run.verify_script("broken", "pass")
    run.agent({"commit": False, "stray": True})
    out = run.verify()
    assert (out["rc"], out["rounds"], out["failure"]) == (1, 1, "broken")
    assert len(run.agent_calls) == 1


def test_verification_refuses_a_dirty_worktree(run):
    (run.worktree / "stray.txt").write_text("x")
    out = run.verify()
    assert out["rc"] == 1 and out["failure"].startswith("Verification refused") and run.agent_calls == []


@pytest.mark.parametrize("file_mode", ["true", "false"])
def test_a_script_committed_executable_but_644_on_disk_verifies_and_ends_executable(run, file_mode):
    sh(run.worktree, "git", "config", "core.fileMode", file_mode)
    script = commit_script(run.worktree, "bin/tool.sh")
    out = run.verify()
    assert out["rc"] == 0 and run.agent_calls == []
    assert script.stat().st_mode & EXEC == EXEC


def test_a_verification_fix_that_commits_the_mode_leaves_a_clean_tree(run):
    run.verify_script("broken", "pass")
    run.agent({"commit": False, "script": "bin/tool.sh"})
    out = run.verify()
    assert out["rc"] == 0 and len(run.agent_calls) == 1
    assert Path(run.worktree, "bin/tool.sh").stat().st_mode & EXEC == EXEC


def test_a_mode_change_beside_a_content_change_is_left_alone(run):
    script = commit_script(run.worktree, "tool.sh")
    script.write_text("#!/bin/sh\necho changed\n")
    refused(run)
    assert script.stat().st_mode & EXEC == 0


def test_an_untracked_file_is_left_alone(run):
    stray = Path(run.worktree, "stray.sh")
    stray.write_text("#!/bin/sh\n")
    stray.chmod(0o644)
    refused(run)
    assert stray.stat().st_mode & EXEC == 0


def test_a_symlink_where_the_index_has_an_executable_is_left_alone(run):
    script = commit_script(run.worktree, "tool.sh")
    script.unlink()
    script.symlink_to("a.txt")
    refused(run)
    assert script.is_symlink() and Path(run.worktree, "a.txt").stat().st_mode & EXEC == 0


def test_a_filename_with_pathspec_syntax_names_only_itself(run):
    commit_script(run.worktree, "bin/a.sh")
    script = commit_script(run.worktree, "bin/[ab].sh")
    script.write_text("#!/bin/sh\necho changed\n")
    refused(run)
    assert script.stat().st_mode & EXEC == 0


def test_a_candidate_with_a_second_hard_link_is_left_alone(run):
    script = commit_script(run.worktree, "tool.sh")
    other = run.root / "elsewhere.sh"
    os.link(script, other)
    refused(run)
    assert script.stat().st_mode & EXEC == 0 and other.stat().st_mode & EXEC == 0


def test_an_executable_on_disk_but_644_in_the_index_is_left_alone(run):
    script = Path(run.worktree, "tool.sh")
    script.write_text("#!/bin/sh\n")
    sh(run.worktree, "git", "add", "tool.sh")
    sh(run.worktree, "git", "commit", "-q", "-m", "tool")
    script.chmod(0o755)
    refused(run)
    assert script.stat().st_mode & EXEC == EXEC


def test_a_ci_run_that_removes_an_execute_bit_is_still_reported_dirty(run):
    script = commit_script(run.worktree, "bin/tool.sh", disk_mode=0o755)
    (run.bin / "verify.sh").write_text(f'#!/bin/sh\n[ -e "{run.root}/ran" ] || {{ touch "{run.root}/ran"; chmod -x "$1/bin/tool.sh"; }}\n'
                                       'echo "Verification passed"\n')
    (run.bin / "verify.sh").chmod(0o755)
    run.agent({"commit": False})
    out = run.verify()
    assert out["rc"] == 1 and out["failure"] == "CI checks passed but left uncommitted or untracked files."
    assert script.stat().st_mode & stat.S_IXUSR == 0


def test_a_fix_that_fails_verification_comments_and_hands_off(run):
    run.verify_script("tests failed")
    run.agent({}, {"commit": False, "outcome": "RESULT: failed stuck"})
    assert run.fix()["rc"] == 1 and run.labelled() and not run.pushed()
    comment = next(c for c in run.comments() if c.startswith("<!-- baton-verify-failed -->"))
    assert "after 1 of 2 fix rounds" in comment and "tests failed" in comment


def test_a_verified_repair_makes_the_author_model_unknown(run):
    run.verify_script("lint broke", "pass")
    run.agent({"model": "gpt-6.1-sol"}, {})
    assert run.fix("codex")["rc"] == 0
    assert (run.root / "state" / f"pr-{PR}-author-models").read_text() == "codex unknown\n"


# --- screenshot review (#50) ----------------------------------------------------------------

@pytest.mark.parametrize("fixer", ["claude", "codex"])
def test_with_screenshot_review_the_fixer_reshoots_into_a_cleared_dir(run, monkeypatch, fixer):
    monkeypatch.setenv("SCREENSHOT_REVIEW", "1")
    shots = Path(env_ctx(), f"pr-{PR}-shots")
    shots.mkdir(parents=True, exist_ok=True)
    (shots / "01-stale-390.png").write_bytes(b"x")
    run.agent(dict(CHECKED))
    run.fix(fixer)
    assert str(shots) in run.prompts[0] and "screenshot" in run.prompts[0].lower()
    assert not (shots / "01-stale-390.png").exists() and shots.is_dir()


def test_without_screenshot_review_the_fix_prompt_names_no_screenshots_dir(run):
    run.agent(dict(CHECKED))
    run.fix("claude")
    assert f"pr-{PR}-shots" not in run.prompts[0] and "{{SHOTS_DIR}}" not in run.prompts[0]


@pytest.mark.parametrize("fixer", ["claude", "codex"])
def test_the_fix_prompt_names_the_e2e_hook_and_the_shots_path_for_the_screenshot_spec(run, monkeypatch, fixer):
    monkeypatch.setenv("SCREENSHOT_REVIEW", "1")
    run.agent(dict(CHECKED))
    run.fix(fixer)
    hook = str(session.resolve(None).repo.e2e_hook)
    assert f"{hook} " in run.prompts[0] and f"pr-{PR}-shots" in run.prompts[0] and "{{SHOTS_DIR}}" not in run.prompts[0]


def test_a_rejected_push_with_an_unreadable_lookup_hands_off_without_replay(run, monkeypatch):
    from baton import common, session

    pushes = []
    real = session.run_process

    def lookup(cmd, **kwargs):
        if "ls-remote" in cmd and pushes:
            return subprocess.CompletedProcess(cmd, 1, "", "connection refused")
        return real(cmd, **kwargs)

    def reject(*args, **kwargs):
        pushes.append(1)
        return common.PushResult(False, detail="pre-receive hook declined")

    monkeypatch.setattr(session, "run_process", lookup)
    monkeypatch.setattr(fix, "push", reject)
    run.agent({})
    assert run.fix()["rc"] == 1
    assert pushes == [1] and run.labelled()
    assert sum("handoff fix_push_failed" in line for line in run.runner_log()) == 1


@pytest.mark.parametrize("outcome", ["RESULT: failed timed out", "RESULT: needs-info a question"])
@pytest.mark.parametrize("recover", [True, False])
def test_grok_partial_commits_use_the_saved_push(run, monkeypatch, outcome, recover):
    from baton import common, handoff

    now, pushes = [1_000], []
    monkeypatch.setattr(handoff, "clock", lambda: now[0])

    def push(*args, **kwargs):
        pushes.append(now[0])
        if recover and now[0] == 1_060:
            return common.push(*args, **kwargs)
        return common.PushResult(False, transient=recover, detail="push failed")

    notices = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text: notices.append(text))
    monkeypatch.setattr(fix, "push", push)
    run.agent({"outcome": outcome})
    if recover:
        assert run.fix("grok")["rc"] == 75 and not run.labelled()
        now[0] = 1_060
    assert run.fix("grok")["rc"] == 1 and run.labelled()
    assert run.pushed() is recover
    assert pushes == ([1_000, 1_060] if recover else [1_000])
    assert len(run.agent_calls) == len(notices) == 1 and outcome in notices[0]


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("partial", [False, True])
def test_a_restart_during_a_landed_fix_continuation_skips_the_worker_and_push(run, monkeypatch, partial, saved):
    from baton import common

    pushes = []

    def push(*args, **kwargs):
        pushes.append(1)
        return common.push(*args, **kwargs)

    monkeypatch.setattr(fix, "push", push)
    main = advance_main(run)
    run.agent({"outcome": "RESULT: failed ran out of time"} if partial else {})

    def interrupt(*args, **kwargs):
        raise InterruptedError("stopped during continuation")

    with monkeypatch.context() as patch:
        if partial:
            patch.setattr(fix.Runner, "handoff", interrupt)
        else:
            patch.setattr(fix.Runner, "refresh_checks", interrupt)
        with pytest.raises(InterruptedError, match="during continuation"):
            run.fix()
    assert run.pushed() and not run.labelled()
    assert_writer_base(run, main)
    forget_writer_record(run)
    if not saved:   # a continuation saved before the runner kept the evidence
        dropped = 0
        for path in (run.root / "state").glob("handoff-*.json"):
            record = json.loads(path.read_text())
            if (record.get("continuation") or {}).pop("base_note", None) is not None:
                path.write_text(json.dumps(record))
                dropped += 1
        assert dropped
    move_main(run)
    assert run.fix()["rc"] == int(partial)
    assert len(run.agent_calls) == len(pushes) == 1
    assert run.labelled() is partial
    assert_writer_base(run, *((main, "fetched") if saved else ("", "unknown")))


@pytest.mark.parametrize("change", ["feedback", "paused", "closed", "issue closed", "landed plus feedback"])
def test_a_waiting_review_push_revalidates_owner_inputs_before_replay_or_continuation(run, monkeypatch, change):
    from baton import common, handoff, session

    now, pushes = [1_000], []
    monkeypatch.setattr(handoff, "clock", lambda: now[0])

    def fail(*args, **kwargs):
        pushes.append(now[0])
        return common.PushResult(False, transient=True, detail="connection refused")

    monkeypatch.setattr(fix, "push", fail)
    monkeypatch.setenv("ROUND", "1")
    run.agent({})
    assert run.fix()["rc"] == 75
    if change in ("feedback", "landed plus feedback"):
        run.fake_gh.set(comments=[{"author": {"login": "owner"}, "body": "Please stop"}])
    if change == "landed plus feedback":
        assert common.push(run.worktree, "HEAD")
    if change == "paused":
        run.fake_gh.set(labels=[{"name": "ready-for-human"}])
    if change == "closed":
        run.fake_gh.set(state="CLOSED")
    if change == "issue closed":
        run.fake_gh.set(issues={"419": {"state": "CLOSED"}})
    now[0] = 1_060
    if change == "paused":
        assert run.fix()["rc"] == 75 and pushes == [1_000] and not run.labelled()
        saved = handoff.load_retry(session.resolve(), "419", handoff.FIX_PUSH, str(PR))
        assert saved["attempts"] == 0
        run.fake_gh.set(labels=[])
        monkeypatch.setattr(fix, "push", common.push)
        assert run.fix()["rc"] == 0 and run.pushed() and len(run.agent_calls) == 1
        return
    assert run.fix()["rc"] != 75
    assert pushes == [1_000] and len(run.agent_calls) == 1
    assert handoff.load_retry(session.resolve(), "419", handoff.FIX_PUSH, str(PR)) is None
    assert run.labelled() is (change in ("feedback", "landed plus feedback"))


def test_restart_after_refreshing_checks_preserves_the_fixers_check_section(run, monkeypatch):
    from baton import handoff

    run.agent({"file": "## Must fix\nnone\n\n## Checks to verify\n- View the updated button\n\nRESULT: fixed\n"})
    restore = handoff.restore_retry

    def interrupt(env, episode, reason, item, pending):
        if pending.get("phase") == "finished":
            raise InterruptedError("stopped after refreshing checks")
        return restore(env, episode, reason, item, pending)

    with monkeypatch.context() as patch:
        patch.setattr(handoff, "restore_retry", interrupt)
        with pytest.raises(InterruptedError, match="after refreshing checks"):
            run.fix()
    assert section(run.body(), "Checks to verify") == "- View the updated button"
    assert run.fix()["rc"] == 0 and len(run.agent_calls) == 1
    assert section(run.body(), "Checks to verify") == "- View the updated button"
