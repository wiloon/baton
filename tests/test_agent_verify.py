"""bin/agent-verify.sh: the launcher a Claude dev or fix run uses to run the repository's checks (#638)."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from baton import agents, prompts

BIN = Path(__file__).resolve().parents[1] / "bin"
LAUNCHER = "agent-verify.sh"


def hook(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def git(wt, *args):
    return subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path):
    """A pinned bin/ (launcher and verify.sh), a worktree, and a request the launcher reads."""
    bin_dir, wt, logs = tmp_path / "bin", tmp_path / "wt", tmp_path / "logs"
    for directory in (bin_dir, wt, logs):
        directory.mkdir()
    for name in ("verify.sh", LAUNCHER):
        if (BIN / name).exists():
            shutil.copy(BIN / name, bin_dir)
    git(wt, "init", "-q")
    git(wt, "commit", "-q", "--allow-empty", "-m", "base")

    class World:
        launcher, worktree, logs_dir, marker = bin_dir / LAUNCHER, wt, logs, tmp_path / "marker"
        runner_logs = tmp_path / "runner-logs"
        request_path = tmp_path / "request.json"
        base = git(wt, "rev-parse", "HEAD")

        def request(self, **fields):
            data = {"worktree": str(wt), "repo": str(tmp_path / "clone"), "base": self.base, "ci_command": "true",
                    "verify_hook": "", "logs": str(logs), "runner_logs": str(self.runner_logs), "runner_log_label": "[o/r]",
                    "verify_tag": "pr-1-agent-verify", "unset": ["SECRET_TOKEN"], **fields}
            self.request_path.write_text(json.dumps(data))
            return data

        def environment(self, **extra):
            return {**os.environ, "BATON_AGENT_WORKTREE": str(wt), "BATON_AGENT_REPO": str(tmp_path / "clone"),
                    "BATON_AGENT_VERIFY_REQUEST": str(self.request_path), **extra}

        def run(self, *args, cwd=None, **extra):
            return subprocess.run([str(self.launcher), *args], cwd=cwd or wt, env=self.environment(**extra),
                                  capture_output=True, text=True)

        def verify_sh(self, data, tag):
            """The runner's call (Fix.verify) for the same worktree and base."""
            child = {**os.environ, "VERIFY_TAG": tag, "LOGS": data["logs"], "RUNNER_LOGS": data["runner_logs"],
                     "RUNNER_LOG_LABEL": data["runner_log_label"], "E2E_GATE": "", "CI_COMMAND": data["ci_command"],
                     "VERIFY_HOOK": data["verify_hook"], "GATE_HOOK": ""}
            return subprocess.run([str(bin_dir / "verify.sh"), str(wt), data["base"]], env=child,
                                  capture_output=True, text=True)

        def newest_log(self, tag_part):
            return sorted(logs.glob(f"*{tag_part}*.log"))[-1]

    return World()


def body(path):
    return Path(path).read_text()


def test_same_exit_status_and_log_body_as_the_runners_verify_for_a_compound_ci_command(world):
    data = world.request(ci_command=f'echo "base={world.base}" && echo marker >&2 && exit 3')
    ran = world.run()
    runner = world.verify_sh(data, "pr-1-verify-0")
    assert ran.returncode == runner.returncode == 3
    assert body(world.newest_log("agent-verify")) == body(world.newest_log("-verify-0"))
    assert "full log: " in ran.stderr and "Last 200 lines" in ran.stderr


def test_same_exit_status_and_log_body_with_a_verify_hook(world, tmp_path):
    verify_hook = hook(tmp_path / "hook", 'echo "hook $2"; echo err >&2; exit 4\n')
    data = world.request(verify_hook=str(verify_hook), ci_command="exit 0")
    ran = world.run()
    runner = world.verify_sh(data, "pr-1-verify-0")
    assert ran.returncode == runner.returncode == 4
    assert body(world.newest_log("agent-verify")) == body(world.newest_log("-verify-0"))
    assert f"hook {world.base}" in body(world.newest_log("agent-verify"))


def test_each_call_leaves_its_own_log_and_a_tagged_runner_log_line(world):
    world.request()
    first, second = world.run(), world.run()
    assert first.returncode == second.returncode == 0
    logs = sorted(world.logs_dir.glob("*-pr-1-agent-verify-*.log"))
    assert len(logs) == 2 and str(logs[0]) in first.stdout + second.stdout
    line = next(Path(world.runner_logs).glob("runner-*.log")).read_text().splitlines()[0]
    assert "[o/r] verify tag=pr-1-agent-verify-" in line
    assert git(world.worktree, "status", "--porcelain") == ""


def test_the_record_comes_from_the_request_and_ignores_an_inherited_id_and_skip_flag(world):
    world.request(issue="7", pr="12", ci_command=f'echo ran >> "{world.marker}"')
    first = world.run(VERIFY_RUN_ID="inherited", VERIFY_SKIP_CHECKS="1", VERIFY_BY="runner", VERIFY_ISSUE="99")
    second = world.run(VERIFY_RUN_ID="inherited", VERIFY_SKIP_CHECKS="1")
    assert first.returncode == second.returncode == 0
    assert world.marker.read_text() == "ran\nran\n"   # the checks ran both times
    rows = [json.loads(line) for line in (world.logs_dir / "verify-records.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and rows[0]["id"] != rows[1]["id"] != "inherited" and rows[0]["id"] != "inherited"
    for row in rows:
        assert (row["type"], row["by"], row["issue"], row["pr"], row["scope"], row["rc"]) == ("run", "agent", "7", "12", "checks", 0)
        assert row["commit"] == world.base and row["dirty"] == "no"


def test_no_e2e_gate_runs(world):
    world.request()
    done = world.run(E2E_GATE="e2e/a.spec.ts", GATE_HOOK="/nonexistent")
    assert done.returncode == 0 and "E2E gate" not in done.stdout


def test_the_checks_do_not_see_the_variables_the_request_names(world):
    world.request(ci_command='echo "token=[${SECRET_TOKEN-unset}] keep=[$KEEP]"', unset=["SECRET_TOKEN"])
    world.run(SECRET_TOKEN="sk-secret", KEEP="yes")
    text = body(world.newest_log("agent-verify"))
    assert "token=[unset] keep=[yes]" in text and "sk-secret" not in text


def refuses(done, world):
    assert done.returncode == 2 and not world.marker.exists()
    assert len(done.stderr.strip().splitlines()) == 1 and "Verification" not in done.stderr
    assert not list(world.logs_dir.glob("*.log"))


def test_refuses_without_a_request(world):
    world.request_path.unlink(missing_ok=True)
    refuses(world.run(), world)
    refuses(world.run(BATON_AGENT_VERIFY_REQUEST=""), world)


def test_refuses_from_another_worktree(world, tmp_path):
    world.request(ci_command=f"touch {world.marker}")
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    refuses(world.run(cwd=other), world)


def test_refuses_when_the_request_names_another_worktree_or_clone_than_the_agents(world, tmp_path):
    world.request(ci_command=f"touch {world.marker}")
    refuses(world.run(BATON_AGENT_WORKTREE=str(tmp_path / "x")), world)
    refuses(world.run(BATON_AGENT_REPO=str(tmp_path / "y")), world)


def test_refuses_any_argument(world):
    world.request(ci_command=f"touch {world.marker}")
    refuses(world.run("--help"), world)
    refuses(world.run(""), world)


def test_refuses_an_unwritable_log_directory(world):
    world.request(ci_command=f"touch {world.marker}", logs=str(world.logs_dir / "missing" / "deeper"))
    done = world.run()
    assert done.returncode == 2 and not world.marker.exists() and len(done.stderr.strip().splitlines()) == 1


# --- prompts ---------------------------------------------------------------------------------

@pytest.mark.parametrize("template", ["dev-prompt.md", "fix-prompt.md", "conflict-fix-prompt.md", "verify-fix-prompt.md"])
def test_shipped_prompts_name_the_launcher_for_claude_and_the_raw_command_for_codex(template):
    launcher = str(BIN / LAUNCHER)
    pairs = [("VENDOR", "x")]
    claude = prompts.render(BIN / template, pairs, adapter=agents.ADAPTERS["claude"])
    codex = prompts.render(BIN / template, pairs, adapter=agents.ADAPTERS["codex"])
    assert f"`{launcher}`" in claude
    assert launcher not in codex and "{{VERIFY_COMMAND}}" not in codex + claude


def test_a_repository_override_chooses_which_placeholder_it_uses(tmp_path):
    override = tmp_path / "dev-prompt.md"
    override.write_text("raw {{CI_COMMAND}} / launcher {{VERIFY_COMMAND}}")
    raw, launcher = prompts.render(override, [], adapter=agents.ADAPTERS["claude"]).split(" / launcher ")
    assert launcher == str(BIN / LAUNCHER) and raw.startswith("raw ") and LAUNCHER not in raw
    assert prompts.render(override, [], adapter=agents.ADAPTERS["codex"]).split(" / launcher ")[1] == raw[4:]


def test_the_dev_prompts_raw_command_carries_the_pinned_base():
    text = prompts.render(BIN / "dev-prompt.md", [("BASE", "abc123")], adapter=agents.ADAPTERS["codex"])
    assert "BASE=abc123" in text and "BASE=origin/main" not in text
