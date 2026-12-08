"""Runner.verify compares a red verify with the pinned base before a repair (#662, ADR 0041):
a fixture Git repository, the production verify.sh, a verify hook that fails and writes structured
results to $VERIFY_RESULTS, and a gate hook that reports the same way."""
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from baton import advisor, baseline, dev, fix, hooks as telemetry, md, nightly as nightly_run, session, verify_report
from structured import SAME, result_line, write_results_hook
from test_fix import BIN, PR, env_ctx, fix_worktree, run, sh   # noqa: F401  (fixtures)


@pytest.fixture
def world(run):
    """RUN with the production verify.sh, a verify hook whose Nth run is red (see `red`) and green
    after that, and a gate hook whose Nth call reports GATE OUTPUTS[N]; the gate's argv is kept."""
    root = run.root
    wt = run.worktree
    sh(wt, "git", "config", "user.email", "t@example.invalid")
    (wt / "e2e").mkdir()
    (wt / "e2e" / "a.spec.ts").write_text("a\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "commit", "-q", "-m", "spec")
    base = sh(wt, "git", "rev-parse", "HEAD")
    (wt / "task.txt").write_text("task\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "commit", "-q", "-m", "task")

    class World:
        pass
    w = World()
    w.run, w.wt, w.base = run, wt, base
    env = session.resolve(os.environ)
    w.gate_hook, w.verify_hook = Path(env.repo.gate_hook), Path(env.repo.verify_hook)
    w.outputs = root / "gate-outputs"
    w.outputs.mkdir()
    (run.bin / "verify.sh").unlink(missing_ok=True)
    (run.bin / "verify.sh").symlink_to(BIN / "verify.sh")
    w.verify_hook.parent.mkdir(parents=True, exist_ok=True)
    w.verify_hook.write_text(f'#!/bin/sh\nn=$(cat "{root}/n" 2>/dev/null || echo 0)\necho $((n+1)) > "{root}/n"\n'
                             f'[ -f "{root}/red-$n.res" ] || exit 0\ncat "{root}/red-$n.out"\n'
                             f'cp "{root}/red-$n.res" "$VERIFY_RESULTS"\n[ -f "{root}/junk" ] && touch "$1/junk.txt"\nexit 1\n')
    w.verify_hook.chmod(0o755)

    def red(*lines, complete=True, log=None, n=0):
        """The Nth verify hook run fails: LINES and the completion proof go to the results file,
        LOG (default: the same text) to the log."""
        text = "\n".join([*lines, *(["BATON-CHECKS complete"] if complete else [])]) + "\n"
        (root / f"red-{n}.res").write_text(text)
        (root / f"red-{n}.out").write_text(text if log is None else log)

    def gate(*outputs, fail_call=None, task_command=":"):
        """The Nth call reports OUTPUTS[N] (the last one when there are more calls): to the results
        file for a base run, to stdout for the gate run by verify.sh, which needs VERIFY_ARTIFACTS."""
        for n, text in enumerate(outputs):
            (w.outputs / str(n)).write_text(text)
        w.gate_hook.write_text(
            f'#!/bin/sh\nmkdir -p "{root}/calls" "{root}/heads"\nn=$(ls "{root}/calls" | wc -l)\necho "$@" > "{root}/calls/$n"\n'
            f'git -C "$1" rev-parse HEAD > "{root}/heads/$n"\n'
            f'f="{w.outputs}/$n"\n[ -f "$f" ] || f="{w.outputs}/{len(outputs) - 1}"\n'
            f'if [ -n "$VERIFY_ARTIFACTS" ]; then [ -d "$VERIFY_ARTIFACTS" ] || exit 7; {task_command}; cat "$f"; '
            'else cat "$f" > "$VERIFY_RESULTS"; fi\n'
            f'[ "$n" = "{fail_call}" ] && exit 1\nexit 0\n')
        w.gate_hook.chmod(0o755)

    def calls():
        folder = root / "calls"
        return [(folder / name).read_text().split() for name in sorted(os.listdir(folder))] if folder.is_dir() else []

    def heads():
        """The detached HEAD each gate call saw in its worktree."""
        folder = root / "heads"
        return [(folder / name).read_text().strip() for name in sorted(os.listdir(folder))] if folder.is_dir() else []

    def verify(env=None, **kwargs):
        env = env or session.resolve(os.environ)
        hooks = telemetry.from_env(env, issue="419", pr=PR, round="")
        runner = fix.Runner(env, hooks=hooks, pr=PR, round="")
        runner.compare_base = True
        out = runner.verify(str(wt), base, "claude", "pr", PR, **kwargs)
        return runner, out

    w.red, w.gate, w.calls, w.heads, w.verify = red, gate, calls, heads, verify
    return w


def twice(*lines):
    return [("\n".join(lines))] * 2


def test_a_failure_matching_the_base_twice_proceeds_without_a_repair(world):
    world.red(result_line())
    world.gate(*twice(result_line()))
    runner, (rc, failure, rounds) = world.verify()
    assert (rc, rounds, world.run.agent_calls) == (0, 0, [])
    assert runner.verify_outcome["disposition"] == "continued"
    assert [c[1:] for c in world.calls()] == [["e2e/a.spec.ts"]] * 2
    assert all(c[0] != str(world.wt) and c[0].endswith("-baseline") for c in world.calls())
    assert not Path(world.calls()[0][0]).exists()   # the comparison worktree is removed
    assert sh(world.wt, "git", "worktree", "list").count("baseline") == 0


def test_two_base_passes_repair_with_the_observed_result_in_the_prompt(world):
    world.red(result_line())
    world.gate(*twice(result_line(status="passed")))
    world.run.agent({"commit": True})
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, len(world.run.agent_calls)) == (0, 1, 1)
    assert "passed both base runs" in world.run.prompts[0] and world.base in world.run.prompts[0]


MIXED = [result_line(), result_line(title="removes a card", error={**SAME, "site": "e2e/a.spec.ts:20"})]


def test_a_mixed_failure_repairs_the_remaining_test_and_calls_out_the_matched_one(world):
    world.red(*MIXED)
    world.gate(*twice(result_line(), result_line(title="removes a card", status="passed")))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    prompt = world.run.prompts[0]
    assert (rc, rounds) == (0, 1)
    assert "adds a card [chromium] (e2e): failed twice on the base" in prompt
    assert "removes a card [chromium] (e2e): passed both base runs" in prompt
    assert "Repair only the failures that are not listed above" in prompt


def test_after_the_repair_the_remaining_base_failure_is_compared_again_and_kept_for_a_follow_up(world):
    world.red(*MIXED)
    world.red(result_line(), n=1)   # the repair fixed one; the base failure is still red
    world.gate(*twice(result_line(), result_line(title="removes a card", status="passed")))
    world.run.agent({"commit": True})
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, len(world.run.agent_calls)) == (0, 1, 1)
    assert runner.verify_outcome["disposition"] == "continued"
    assert len(world.calls()) == 2   # the base runs of the first check were reused
    (identity,) = runner.confirmed.of(baseline.PREEXISTING)
    assert identity[3] == "adds a card"


def test_a_pass_and_a_failure_on_the_base_is_flaky_and_stops_without_a_repair(world):
    world.red(result_line())
    world.gate(result_line(), result_line(status="passed"))
    runner, (rc, failure, rounds) = world.verify()
    assert (rc, rounds, world.run.agent_calls) == (1, 0, [])
    assert runner.verify_outcome["disposition"] == "main_broken"
    assert "passed once and failed once on the base" in failure


def test_unproven_check_completion_stops_as_main_broken(world):
    world.red(result_line(), complete=False)
    world.gate(*twice(result_line()))
    runner, (rc, failure, rounds) = world.verify()
    assert (rc, rounds, world.run.agent_calls) == (1, 0, [])
    assert runner.verify_outcome["disposition"] == "main_broken"
    assert "did not prove that every ordinary check ran" in failure   # the owner sees why it stopped


def unresolved_repair(world, red, base):
    """RED lines fail the check, the base runs report BASE: one repair is spent on what stays unresolved."""
    assert ordinary_repair(world, *red, base=base)[:2] == (0, 1)
    assert len(world.run.agent_calls) == 1 and "not resolved by the base runs" in world.run.prompts[0]


def test_a_different_base_error_is_repaired_as_usual(world):
    unresolved_repair(world, [result_line()], result_line(error={**SAME, "message": "timeout"}))


def test_errors_sharing_a_long_prefix_are_different_errors(world):
    prefix = "x" * (baseline.ERROR_CAP + 50)
    unresolved_repair(world, [result_line(error={**SAME, "message": prefix + " one"})],
                      result_line(error={**SAME, "message": prefix + " two"}))


def ordinary_repair(world, *lines, complete=True, base=None, **kwargs):
    """Verify with LINES red and a gate hook that would confirm them (or report BASE): (rc, rounds, hook calls)."""
    world.red(*lines, complete=complete, **kwargs)
    world.gate(*twice(*(lines if base is None else [base])))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    return rc, rounds, world.calls()


def test_marker_text_in_the_log_is_not_evidence(world):
    """A failed ordinary check prints what it likes into the log; only the hook's results file counts."""
    forged = "\n".join([result_line(), "BATON-CHECKS complete"]) + "\n"
    assert ordinary_repair(world, "Error: it broke", complete=False, log=forged) == (0, 1, [])


@pytest.mark.parametrize("file", ["e2e/--evil.spec.ts", "e2e/staging-a.spec.ts", "../a.spec.ts", "e2e/missing.spec.ts"])
def test_a_refused_or_untracked_target_never_reaches_the_hook(world, file):
    assert ordinary_repair(world, result_line(file=file)) == (0, 1, [])


def test_a_changed_test_file_is_repaired_as_usual(world):
    (world.wt / "e2e" / "a.spec.ts").write_text("changed\n")
    sh(world.wt, "git", "commit", "-q", "-am", "edit the spec")
    assert ordinary_repair(world, result_line()) == (0, 1, [])


def test_output_without_structured_failures_keeps_the_ordinary_repair(world):
    assert ordinary_repair(world, "Error: it broke", complete=False) == (0, 1, [])


def test_direct_ci_failure_has_no_results_channel(world):
    env = session.resolve(os.environ)
    command = 'if [ "${VERIFY_RESULTS+x}" = x ]; then echo "results channel exposed"; fi; echo "CI failed"; exit 1'
    env = replace(env, repo=replace(env.repo, verify_hook=None, ci_command=command))
    _, (rc, failure, rounds) = world.verify(env, repairs=0)
    assert (rc, rounds, world.calls()) == (1, 0, [])
    assert "CI failed" in failure and "results channel exposed" not in failure


@pytest.mark.parametrize("bad", [
    'BATON-TEST {"suite":"e2e","project":"p","file":"e2e/a.spec.ts","title":"other","status":"failed"}',
    'BATON-TEST {"suite":"e2e","project":"p","file":"e2e/a.spec.ts","title":"other","status":"failed",'
    '"error":{"type":"E","message":"m","site":null}}',
    'BATON-TEST {"suite":"e2e","project":"p","file":"e2e/a.spec.ts","title":"other","status":"failed",'
    '"error":{"type":"E","message":"m","site":"/etc/passwd:1"}}',
    "BATON-TEST not json",
    "BATON-TEST",
])
def test_an_invalid_failure_record_blocks_the_continuation(world, bad):
    unresolved_repair(world, [result_line(), bad], result_line())


def test_a_failed_setup_keeps_the_ordinary_repair(world, monkeypatch):
    monkeypatch.setattr(dev, "copy_env_files", lambda wt, env_files: ["web/.env"])
    assert ordinary_repair(world, result_line()) == (0, 1, [])


def test_the_provisioner_reports_missing_files_and_ignores_indented_comments(tmp_path):
    wt, source = tmp_path / "wt", tmp_path / "env"
    wt.mkdir()
    source.mkdir()
    sh(wt, "git", "init", "-q")
    (source / "a.env").write_text("A=1\n")
    (wt / ".worktreeinclude").write_text("  # a note\na.env\nmissing.env\n")
    assert dev.copy_env_files(wt, source) == ["missing.env"]
    assert (wt / "a.env").read_text() == "A=1\n"


def test_a_target_resolving_outside_the_base_worktree_is_not_run(tmp_path):
    inside = tmp_path / "wt"
    (inside / "e2e").mkdir(parents=True)
    (inside / "e2e" / "a.spec.ts").write_text("a\n")
    (tmp_path / "outside.ts").write_text("x\n")
    (inside / "e2e" / "link.spec.ts").symlink_to(tmp_path / "outside.ts")
    assert baseline._inside(inside, "e2e/a.spec.ts")
    assert not baseline._inside(inside, "e2e/link.spec.ts")
    assert not baseline._inside(inside, "e2e/gone.spec.ts")


def test_the_comparison_is_off_unless_the_caller_asks(world):
    world.red(result_line())
    world.gate(*twice(result_line()))
    world.run.agent({"commit": True})
    runner = fix.Runner(session.resolve(os.environ), hooks=telemetry.from_env(session.resolve(os.environ), issue="419", pr=PR, round=""), pr=PR, round="")
    assert runner.verify(str(world.wt), world.base, "claude", "pr", PR)[0] == 0
    assert world.calls() == [] and len(world.run.agent_calls) == 1


def test_a_red_check_that_leaves_files_behind_does_not_continue(world):
    (world.run.root / "junk").write_text("")
    world.red(result_line())
    world.gate(*twice(result_line()))
    world.run.agent({"commit": True})
    runner, (_, _, rounds) = world.verify()
    assert rounds == 1 and len(world.run.agent_calls) == 1   # a repair was spent, not a continuation


def gated(world, gate_output, **kwargs):
    """The issue asks for a gate after the red check; the hook's calls after the two base runs are the gate."""
    world.red(result_line())
    world.gate(*twice(result_line()), gate_output, **kwargs)
    world.run.fake_gh.set(issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts --repeat-each=15\n"}},
                          body=world.run.body().replace("completion=partial", "completion=complete"))


def test_the_skipped_gate_runs_through_verify_sh_on_the_task_head_before_continuing(world):
    gated(world, "15 passed")
    runner, (rc, _, _) = world.verify()
    assert rc == 0 and runner.verify_outcome["disposition"] == "continued"
    last = world.calls()[-1]
    assert last == [str(world.wt), "e2e/a.spec.ts", "--repeat-each=15"]   # the hook demands VERIFY_ARTIFACTS
    assert runner.gate_result == "E2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed)"


def test_the_skipped_gate_cannot_restore_a_tree_changed_by_ordinary_checks(world):
    (world.run.root / "junk").touch()
    gated(world, "15 passed", task_command='rm "$1/junk.txt"')
    _, (rc, failure, rounds) = world.verify(repairs=0)
    assert (rc, rounds) == (1, 0)
    assert "left uncommitted or untracked files, or moved HEAD" in failure
    assert len(world.calls()) == 2
    assert (world.wt / "junk.txt").exists()


def test_a_red_gate_blocks_the_continuation(world):
    world.red(result_line())
    world.gate(*twice(result_line()), "boom", fail_call=2)
    world.run.fake_gh.set(issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts\n"}},
                          body=world.run.body().replace("completion=partial", "completion=complete"))
    world.run.agent({"commit": True})
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, len(world.run.agent_calls)) == (0, 1, 1)
    assert "Verification failed" in world.run.prompts[0] and "boom" in world.run.prompts[0]


def test_confirmed_failures_become_stable_follow_up_entries():
    comparison = baseline.Comparison(sha="f" * 40, outcomes={("e2e", "chromium", "e2e/a.spec.ts", "adds a card"): (baseline.PREEXISTING, SAME)})
    (entry,) = baseline.follow_ups(comparison, "https://github.com/acme/app/issues/419")
    assert entry.startswith("- [bug] [") and "e2e/a.spec.ts › adds a card" in entry and "f" * 40 in entry and "/issues/419" in entry
    body = "## What changed\nx\n\n## Follow-ups\nnone\n\n## Checks to verify\nnone\n"
    once = md.add_items("Follow-ups", body, [entry])
    assert md.items(md.section("Follow-ups", once)) == [("bug", entry[len("- [bug] "):])]
    assert md.add_items("Follow-ups", once, [entry]) == once   # replay adds no duplicate
    assert "## Checks to verify" in once


def test_follow_ups_and_evidence_redact_secrets_before_publication():
    secret = "sk-live-0123456789abcdef"
    error = {**SAME, "message": f"token {secret} rejected"}
    comparison = baseline.Comparison(sha="f" * 40, outcomes={("e2e", "chromium", "e2e/a.spec.ts", f"uses {secret}"): (baseline.PREEXISTING, error)})
    redact = lambda text: advisor.redact(text, {secret})
    entries = baseline.follow_ups(comparison, "https://github.com/acme/app/issues/419", redact=redact)
    assert secret not in "\n".join(entries) and "[redacted]" in "\n".join(entries)
    assert secret not in baseline.evidence(comparison, redact)


def test_parse_results_redacts_roots_and_keeps_incomplete_evidence_as_invalid():
    line = 'BATON-TEST {"suite":"e2e","project":"p","file":"e2e/a.ts","title":"t","status":"failed","error":{"type":"E","message":"\\u001b[31mbad\\u001b[0m /wt/x/a.ts","site":"/wt/x/a.ts:3"}}'
    results = verify_report.parse_results(line + '\nBATON-TEST {"file":"e2e/b.ts","status":"failed"}\nBATON-TEST not json\n', "/wt/x")
    assert results[("e2e", "p", "e2e/a.ts", "t")]["error"] == {"type": "E", "message": "bad a.ts", "site": "a.ts:3"}
    assert sorted(r["status"] for r in results.values()) == ["failed", "invalid", "invalid"]
    full = "m" * 900
    given = 'BATON-TEST {"suite":"s","project":"p","file":"a.ts","title":"t","status":"failed","error":{"type":"E","message":"%s","site":"a.ts:1"}}' % full
    assert verify_report.parse_results(given)[("s", "p", "a.ts", "t")]["error"]["message"] == full


def nightly(world, *lines, sha=None, age=60, rc=1, complete=True):
    """The repository's latest nightly record, built and written as the nightly run does, AGE seconds old."""
    text = "\n".join([*lines, *(["BATON-CHECKS complete"] if complete else [])])
    env = session.resolve(os.environ)
    baseline.write_nightly(env.dirs.state,
                           baseline.nightly_record(sha or world.base, time.time() - age, rc, text))


def continues_on_the_record(world):
    """A red verify the stored record answers: it continues, with no repair and no targeted run."""
    world.red(result_line())
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.run.agent_calls, world.calls()) == (0, 0, [], [])
    assert runner.verify_outcome["disposition"] == "continued"


def test_a_usable_nightly_record_answers_the_comparison_without_a_targeted_run(world):
    nightly(world, result_line(), result_line())
    continues_on_the_record(world)


def test_a_nightly_pass_pair_repairs_with_the_observed_result(world):
    world.red(result_line())
    nightly(world, result_line(status="passed"), result_line(status="passed"))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.calls()) == (0, 1, [])
    assert "passed both base runs" in world.run.prompts[0]


@pytest.mark.parametrize("kind", ["missing", "stale", "future", "wrong-sha", "one-observation", "other-project", "skipped",
                                  "unreadable", "no-completion", "string-completion", "failed-without-error",
                                  "empty-site", "absolute-site", "huge-completed-at"])
def test_a_record_that_cannot_answer_falls_back_to_the_targeted_run_on_the_pinned_commit(world, kind):
    world.red(result_line())
    world.gate(*twice(result_line()))
    both = [result_line(), result_line()]
    env = session.resolve(os.environ)
    if kind == "stale":
        nightly(world, *both, age=baseline.NIGHTLY_MAX_AGE)
    elif kind == "future":
        nightly(world, *both, age=-5)
    elif kind == "wrong-sha":
        nightly(world, *both, sha="b" * 40)
    elif kind == "one-observation":
        nightly(world, result_line())
    elif kind == "other-project":
        nightly(world, *[result_line(project="firefox")] * 2)
    elif kind == "skipped":
        nightly(world, result_line(), result_line(status="skipped"))
    elif kind == "no-completion":
        nightly(world, *both, complete=False)
    elif kind in ("string-completion", "failed-without-error", "empty-site", "absolute-site", "huge-completed-at"):
        nightly(world, *both)
        path = baseline.nightly_path(env.dirs.state)
        record = json.loads(path.read_text())
        if kind == "string-completion":
            record["complete"] = "false"
        elif kind == "huge-completed-at":
            record["completed_at"] = 10 ** 400
        elif kind == "failed-without-error":
            del record["observations"][0]["error"]
        else:
            record["observations"][0]["error"]["site"] = "" if kind == "empty-site" else "/abs/a.spec.ts:1"
        path.write_text(json.dumps(record))
    elif kind == "unreadable":
        path = baseline.nightly_path(env.dirs.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds) == (0, 0)
    assert [c[1:] for c in world.calls()] == [["e2e/a.spec.ts"]] * 2
    assert all(c[0].endswith("-baseline") for c in world.calls())
    assert world.heads() == [world.base] * 2   # both targeted runs ran on the pinned commit


def test_a_record_a_real_night_wrote_answers_the_comparison_for_the_pinned_commit(world):
    """nightly.run on an origin whose main is the pinned commit, its hook writing two passed-or-failed
    lines per test, then Runner.verify consuming the record that night left."""
    root, env = world.run.root, session.resolve(os.environ)
    origin, clone = root / "night-origin.git", root / "night-clone"
    sh(root, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(world.wt, "git", "push", "-q", str(origin), f"{world.base}:refs/heads/main")
    sh(root, "git", "clone", "-q", str(origin), str(clone))
    hook = root / "night-hook"
    write_results_hook(hook, [result_line(), result_line(), "BATON-CHECKS complete"], rc=1)
    for folder in ("logs", "wts", "secrets"):
        (root / folder).mkdir(exist_ok=True)
    assert nightly_run.run(state=root / "state", gh_repo=env.repo.gh_repo, repo_state=env.dirs.state, logs=root / "logs",
                           wt_root=root / "wts", repo=clone, env_files=root / "secrets", hook=hook, tools=None,
                           notify=lambda *a: None, log=lambda message: None) == 1
    assert baseline.load_nightly(env.dirs.state)["sha"] == world.base
    continues_on_the_record(world)


# --- verify records (#724): one run row per verify.sh run, one disposition row per judged run -----------

def records_file():
    return session.resolve(os.environ).dirs.logs / "verify-records.jsonl"


def ledger():
    """The parsed lines of verify-records.jsonl; every non-blank line must parse."""
    path = records_file()
    return [json.loads(line) for line in path.read_text().split("\n") if line] if path.exists() else []


def trail():
    """[(scope, [dispositions])] per run row, in order; each disposition row must name a recorded run."""
    rows = ledger()
    runs = [row for row in rows if row["type"] == "run"]
    assert len({row["id"] for row in runs}) == len(runs)
    assert {row["id"] for row in rows if row["type"] == "disposition"} <= {row["id"] for row in runs}
    return [(run["scope"], [row["disposition"] for row in rows if row["type"] == "disposition" and row["id"] == run["id"]]) for run in runs]


def test_a_pass_records_one_run_and_its_passed_disposition(world):
    world.verify()
    assert trail() == [("checks", ["passed"])]
    run = ledger()[0]
    assert (run["by"], run["pr"], run["dirty"], run["rc"]) == ("runner", str(PR), "no", 0)
    assert run["commit"] == sh(world.wt, "git", "rev-parse", "HEAD")


def test_an_issue_run_carries_its_number_and_the_runners_pr(world):
    env = session.resolve(os.environ)
    runner = fix.Runner(env, hooks=telemetry.from_env(env, issue="419", pr="55", round=""), pr="55", round="")
    assert runner.verify(str(world.wt), world.base, "claude", "issue", "419")[0] == 0
    run = ledger()[0]
    assert (run["issue"], run["pr"]) == ("419", "55")


def test_a_green_run_that_leaves_files_is_dirty(world):
    world.verify_hook.write_text('#!/bin/sh\ntouch "$1/junk.txt"\n')
    _, (rc, _, rounds) = world.verify(repairs=0)
    assert (rc, rounds) == (1, 0) and trail() == [("checks", ["dirty"])]


def test_a_flaky_base_is_recorded_as_main_broken(world):
    world.red(result_line())
    world.gate(result_line(), result_line(status="passed"))
    world.verify()
    assert trail() == [("checks", ["main_broken"])]


def test_a_continuation_without_a_gate_leaves_the_ordinary_pair_only(world):
    nightly(world, result_line(), result_line())
    continues_on_the_record(world)
    assert trail() == [("checks", ["continued"])]


def test_a_continuation_through_a_passing_gate_has_two_runs(world):
    gated(world, "15 passed")
    world.verify()
    assert trail() == [("checks", ["continued"]), ("gate-only", ["gate_passed"])]
    ordinary, gate = (row for row in ledger() if row["type"] == "run")
    assert ordinary["id"] != gate["id"] and gate["tag"].endswith("-gate")


def test_a_red_gate_fails_the_attempt_and_the_repair_passes_under_a_new_id(world):
    world.red(result_line())
    world.gate(*twice(result_line()), "boom", fail_call=2)
    world.run.fake_gh.set(issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts\n"}},
                          body=world.run.body().replace("completion=partial", "completion=complete"))
    world.run.agent({"commit": True})
    world.verify()
    assert trail() == [("checks", ["failed"]), ("gate-only", ["gate_failed"]), ("checks", ["passed"])]


def test_a_gate_that_leaves_files_is_dirty_and_the_attempt_failed(world):
    gated(world, "15 passed", task_command='touch "$1/more.txt"')
    world.verify(repairs=0)
    assert trail() == [("checks", ["failed"]), ("gate-only", ["dirty"])]


def test_a_failed_attempt_then_a_successful_repair_has_two_ids(world):
    assert ordinary_repair(world, result_line(), base=result_line(status="passed"))[:2] == (0, 1)
    assert trail() == [("checks", ["failed"]), ("checks", ["passed"])]


def test_a_record_that_cannot_be_appended_leaves_the_verify_result_unchanged(world, monkeypatch):
    shape = lambda out: (out[0], out[1].split(" (")[0], out[2])
    _, clean = world.verify()
    records_file().unlink()
    records_file().mkdir()
    _, broken = world.verify()
    assert shape(broken) == shape(clean)
    monkeypatch.setattr(fix.notify, "append", lambda *a: (_ for _ in ()).throw(OSError("full")))   # the diagnostic fails too
    _, again = world.verify()
    assert shape(again) == shape(clean)


def test_a_fragment_before_the_disposition_stays_on_its_own_line(world, monkeypatch):
    real = fix.Runner.run_script

    def torn(self, *args, **kwargs):
        done = real(self, *args, **kwargs)   # the script has written its run record
        with open(records_file(), "a") as file:
            file.write('{"type": "disposition", "id"')
        return done
    monkeypatch.setattr(fix.Runner, "run_script", torn)
    world.verify()
    lines = records_file().read_text().split("\n")
    assert json.loads(lines[0])["type"] == "run" and lines[1] == '{"type": "disposition", "id"'
    assert json.loads(lines[2])["disposition"] == "passed"


def test_concurrent_shell_runs_and_the_disposition_writer_leave_whole_lines(world):
    import subprocess
    child = {**os.environ, "LOGS": str(records_file().parent), "VERIFY_TAG": "other", "CI_COMMAND": "true", "E2E_GATE": "", "VERIFY_HOOK": ""}
    procs = [subprocess.Popen([str(world.run.bin / "verify.sh"), str(world.wt), world.base], env=child,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(8)]
    world.verify()
    assert [proc.wait() for proc in procs] == [0] * 8
    assert len([row for row in ledger() if row["type"] == "run"]) == 9
    assert [row["disposition"] for row in ledger() if row["type"] == "disposition"] == ["passed"]
