"""Runner.verify compares a red verify with the pinned base before a repair (#662, ADR 0041):
a fixture Git repository, a fake verify.sh and a real gate hook that prints structured results."""
import json
import os
from pathlib import Path

import pytest

from baton import baseline, fix, hooks as telemetry, md, session, verify_report
from test_fix import PR, env_ctx, fix_worktree, run, sh   # noqa: F401  (fixtures)

SAME = {"type": "Error", "message": "expected 1 got 2", "site": "e2e/a.spec.ts:10"}


def result_line(file="e2e/a.spec.ts", title="adds a card", status="failed", error=SAME, project="chromium"):
    data = {"suite": "e2e", "project": project, "file": file, "title": title, "status": status}
    if status == "failed":
        data["error"] = error
    return "BATON-TEST " + json.dumps(data)


@pytest.fixture
def world(run):
    """RUN with a red first verify (LOG lines, then green) and a gate hook whose Nth call prints
    GATE_OUTPUTS[N]; the hook's argv is kept in `hook_calls`."""
    root = run.root
    wt = run.worktree
    sh(wt, "git", "config", "user.email", "t@example.invalid")
    base = sh(wt, "git", "rev-parse", "HEAD")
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
    w.hook_calls = []
    env = session.resolve(os.environ)
    w.gate_hook = Path(env.repo.gate_hook)
    w.gate_hook.parent.mkdir(parents=True, exist_ok=True)
    w.outputs = root / "gate-outputs"
    w.outputs.mkdir()

    def red(*lines, complete=True):
        log = root / "red.log"
        log.write_text("\n".join([*lines, *(["BATON-CHECKS complete"] if complete else [])]) + "\n")
        script = run.bin / "verify.sh"
        script.write_text(f'#!/bin/sh\nn=$(cat "{root}/n" 2>/dev/null || echo 0)\necho $((n+1)) > "{root}/n"\n'
                          f'if [ "$n" = 0 ]; then echo "Verification failed (exit 1, 1s; full log: {log})." >&2; '
                          f'echo "Last 200 lines:" >&2; cat "{log}" >&2; exit 1; fi\n'
                          f'echo "Verification passed"\n')
        script.chmod(0o755)

    def gate(*outputs, fail_call=None):
        """The Nth call prints OUTPUTS[N] (the last one when there are more calls); FAIL_CALL exits 1."""
        for n, text in enumerate(outputs):
            (w.outputs / str(n)).write_text(text)
        w.gate_hook.write_text(f'#!/bin/sh\nmkdir -p "{root}/calls"\nn=$(ls "{root}/calls" | wc -l)\n'
                               f'echo "$@" > "{root}/calls/$n"\nf="{w.outputs}/$n"\n[ -f "$f" ] || f="{w.outputs}/{len(outputs) - 1}"\n'
                               f'cat "$f"\n[ "$n" = "{fail_call}" ] && exit 1\nexit 0\n')
        w.gate_hook.chmod(0o755)

    def calls():
        folder = root / "calls"
        return [(folder / name).read_text().split() for name in sorted(os.listdir(folder))] if folder.is_dir() else []

    def verify(**kwargs):
        env = session.resolve(os.environ)
        hooks = telemetry.from_env(env, issue="419", pr=PR, round="")
        runner = fix.Runner(env, hooks=hooks, pr=PR, round="")
        out = runner.verify(str(wt), base, "claude", "pr", PR, compare_base=True, **kwargs)
        return runner, out

    w.red, w.gate, w.calls, w.verify = red, gate, calls, verify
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


def test_a_mixed_failure_repairs_the_remaining_test_and_calls_out_the_matched_one(world):
    other = result_line(title="removes a card", error={**SAME, "site": "e2e/a.spec.ts:20"})
    world.red(result_line(), other)
    world.gate(*twice(result_line(), result_line(title="removes a card", status="passed")))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    prompt = world.run.prompts[0]
    assert (rc, rounds) == (0, 1)
    assert "adds a card [chromium] (e2e): failed twice on the base" in prompt
    assert "removes a card [chromium] (e2e): passed both base runs" in prompt
    assert "Repair only the failures that are not listed above" in prompt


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
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.run.agent_calls) == (1, 0, [])
    assert runner.verify_outcome["disposition"] == "main_broken"


def test_a_different_base_error_is_repaired_as_usual(world):
    world.red(result_line())
    world.gate(*twice(result_line(error={**SAME, "message": "timeout"})))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, len(world.run.agent_calls)) == (0, 1, 1)
    assert "not resolved by the base runs" in world.run.prompts[0]


@pytest.mark.parametrize("file", ["e2e/--evil.spec.ts", "e2e/staging-a.spec.ts", "../a.spec.ts", "e2e/missing.spec.ts"])
def test_a_refused_or_untracked_target_never_reaches_the_hook(world, file):
    world.red(result_line(file=file))
    world.gate(*twice(result_line(file=file)))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.calls()) == (0, 1, [])


def test_a_changed_test_file_is_repaired_as_usual(world):
    (world.wt / "e2e" / "a.spec.ts").write_text("changed\n")
    sh(world.wt, "git", "commit", "-q", "-am", "edit the spec")
    world.red(result_line())
    world.gate(*twice(result_line()))
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.calls()) == (0, 1, [])


def test_output_without_structured_failures_keeps_the_ordinary_repair(world):
    world.red("Error: it broke", complete=False)
    world.gate("")
    world.run.agent({"commit": True})
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.calls()) == (0, 1, [])


def test_a_failed_setup_keeps_the_ordinary_repair(world, monkeypatch):
    world.red(result_line())
    world.gate(*twice(result_line()))
    world.run.agent({"commit": True})
    monkeypatch.setattr(baseline, "_missing_env_files", lambda wt: ["web/.env"])
    _, (rc, _, rounds) = world.verify()
    assert (rc, rounds, world.calls()) == (0, 1, [])


def test_the_comparison_is_off_unless_the_caller_asks(world):
    world.red(result_line())
    world.gate(*twice(result_line()))
    world.run.agent({"commit": True})
    runner = fix.Runner(session.resolve(os.environ), hooks=telemetry.from_env(session.resolve(os.environ), issue="419", pr=PR, round=""), pr=PR, round="")
    assert runner.verify(str(world.wt), world.base, "claude", "pr", PR)[0] == 0
    assert world.calls() == [] and len(world.run.agent_calls) == 1


def gated(world, gate_output, rc=0):
    """The issue asks for a gate after the red check; the hook's calls after the two base runs are the gate."""
    world.red(result_line())
    world.gate(*twice(result_line()), gate_output)
    world.run.fake_gh.set(issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts --repeat-each=15\n"}},
                          body=world.run.body().replace("completion=partial", "completion=complete"))


def test_the_skipped_gate_runs_on_the_task_head_before_continuing(world):
    gated(world, "15 passed")
    runner, (rc, _, _) = world.verify()
    assert rc == 0 and runner.verify_outcome["disposition"] == "continued"
    last = world.calls()[-1]
    assert last == [str(world.wt), "e2e/a.spec.ts", "--repeat-each=15"]
    assert runner.gate_result == "E2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed)"


def test_a_red_gate_blocks_the_continuation(world):
    world.red(result_line())
    world.gate(*twice(result_line()), "boom", fail_call=2)
    world.run.fake_gh.set(issues={"419": {"body": "Goal\n\n## E2E gate\ne2e/a.spec.ts\n"}},
                          body=world.run.body().replace("completion=partial", "completion=complete"))
    world.run.agent({"commit": True})
    runner, (rc, _, rounds) = world.verify()
    assert (rc, rounds, len(world.run.agent_calls)) == (0, 1, 1)
    assert "E2E gate failed" in world.run.prompts[0]


def test_confirmed_failures_become_stable_follow_up_entries():
    comparison = baseline.Comparison(sha="f" * 40, outcomes={("e2e", "chromium", "e2e/a.spec.ts", "adds a card"): (baseline.PREEXISTING, SAME)})
    (entry,) = baseline.follow_ups(comparison, "https://github.com/acme/app/issues/419")
    assert entry.startswith("- [bug] [") and "e2e/a.spec.ts › adds a card" in entry and "f" * 40 in entry and "/issues/419" in entry
    body = "## What changed\nx\n\n## Follow-ups\nnone\n\n## Checks to verify\nnone\n"
    once = md.add_items("Follow-ups", body, [entry])
    assert md.items(md.section("Follow-ups", once)) == [("bug", entry[len("- [bug] "):])]
    assert md.add_items("Follow-ups", once, [entry]) == once   # replay adds no duplicate
    assert "## Checks to verify" in once


def test_parse_results_redacts_roots_and_drops_incomplete_evidence():
    line = 'BATON-TEST {"suite":"e2e","project":"p","file":"e2e/a.ts","title":"t","status":"failed","error":{"type":"E","message":"\\u001b[31mbad\\u001b[0m /wt/x/a.ts","site":"/wt/x/a.ts:3"}}'
    results = verify_report.parse_results(line + '\nBATON-TEST {"file":"e2e/b.ts","status":"failed"}\nBATON-TEST not json\n', "/wt/x")
    assert list(results) == [("e2e", "p", "e2e/a.ts", "t")]
    assert results[("e2e", "p", "e2e/a.ts", "t")]["error"] == {"type": "E", "message": "bad a.ts", "site": "a.ts:3"}
