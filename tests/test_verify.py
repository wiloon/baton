"""bin/verify.sh: the repository's checks before a push, then the E2E gate its issue asks for.

What the checks are is the repository's: a verify hook on this host or, with none, its CI command.
A deployment's own hooks are tested where they live."""
import json
import os
import re
from conftest import git_with_identity, init_empty_repo, read_verify_records, runner_log
from pathlib import Path
import shutil
import subprocess

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"
# A hook leaves a file in the attempt's artifact directory when WRITE_ARTIFACT names one.
WRITE = '[ -z "$WRITE_ARTIFACT" ] || echo trace > "$VERIFY_ARTIFACTS/$WRITE_ARTIFACT"\n'


def hook(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def world(tmp_path):
    bin_dir, hooks, wt = tmp_path / "bin", tmp_path / "hooks", tmp_path / "wt"
    for directory in (bin_dir, hooks, wt):
        directory.mkdir()
    shutil.copy(BIN / "verify.sh", bin_dir)
    calls = tmp_path / "calls"

    class World:
        def __init__(self):
            self.calls, self.fail = calls, tmp_path / "fail"
            self.verify_hook = hook(hooks / "verify", f'echo "verify $* gate=$E2E_GATE" >> "{calls}"\necho checks-output\n'
                                                      f'echo "$VERIFY_ARTIFACTS" >> "{calls}-artifacts"\n{WRITE}'
                                                      f'[ ! -e "{self.fail}-verify" ]\n')
            self.gate_hook = hook(hooks / "gate", f'echo "gate $*" >> "{calls}"\necho gate-output\n'
                                                  f'printf "  \\033[32m15 passed\\033[39m (7.9m)\\r\\n\\n"\n'
                                                  f'echo "$VERIFY_ARTIFACTS" >> "{calls}-artifacts"\n{WRITE}[ ! -e "{self.fail}-gate" ]\n')

        def lines(self):
            return self.calls.read_text().splitlines() if self.calls.exists() else []

        def artifact_dirs(self):
            """The VERIFY_ARTIFACTS each hook call saw."""
            seen = Path(f"{calls}-artifacts")
            return seen.read_text().splitlines() if seen.exists() else []

        def records(self):
            """The parsed lines of verify-records.jsonl; every line must parse."""
            return read_verify_records(tmp_path / "logs" / "verify-records.jsonl")

        def verify(self, gate="", verify_hook=True, gate_hook=True, ci=f'echo "ci $(pwd)" >> "{calls}"', write="", path=None, **extra):
            env = {**os.environ, "LOGS": str(tmp_path / "logs"), "VERIFY_TAG": "t", "E2E_GATE": gate, "CI_COMMAND": ci,
                   "RUNNER_LOG": "", "WRITE_ARTIFACT": write,
                   "VERIFY_HOOK": str(self.verify_hook) if verify_hook else "",
                   "GATE_HOOK": str(self.gate_hook) if gate_hook else "", **extra, **({"PATH": path} if path else {})}
            return subprocess.run([str(bin_dir / "verify.sh"), str(wt), "origin/main"], capture_output=True, text=True, env=env)
    return World()


def test_the_verify_hook_runs_with_the_worktree_base_and_gate(world):
    done = world.verify(gate="e2e/a.spec.ts")
    assert done.returncode == 0, done.stderr
    assert world.lines()[0] == f"verify {world.calls.parent / 'wt'} origin/main gate=e2e/a.spec.ts"
    assert "Verification passed" in done.stdout


def test_without_a_verify_hook_the_ci_command_runs_in_the_worktree(world):
    assert world.verify(verify_hook=False).returncode == 0
    assert world.lines() == [f"ci {world.calls.parent / 'wt'}"]


def test_a_red_check_fails_with_its_output_and_a_logged_duration(world):
    Path(f"{world.fail}-verify").touch()
    done = world.verify()
    assert done.returncode != 0 and "checks-output" in done.stderr
    assert "duration=" in runner_log(world.calls.parent / "logs")


def test_the_gate_runs_after_green_checks_and_reports_its_last_line(world):
    done = world.verify(gate="e2e/invite-link.spec.ts --repeat-each=15")
    assert done.returncode == 0, done.stderr
    assert world.lines()[1] == f"gate {world.calls.parent / 'wt'} e2e/invite-link.spec.ts --repeat-each=15"
    assert "E2E gate passed: e2e/invite-link.spec.ts --repeat-each=15 (15 passed (7.9m))" in done.stdout


def test_a_red_gate_fails_verification(world):
    Path(f"{world.fail}-gate").touch()
    done = world.verify(gate="e2e/a.spec.ts")
    assert done.returncode != 0 and "gate-output" in done.stderr and "E2E gate passed" not in done.stdout


def test_red_checks_stop_before_the_gate(world):
    Path(f"{world.fail}-verify").touch()
    assert world.verify(gate="e2e/a.spec.ts").returncode != 0
    assert [line for line in world.lines() if line.startswith("gate")] == []


def test_a_gate_with_no_gate_hook_fails_rather_than_passing_unrun(world):
    done = world.verify(gate="e2e/a.spec.ts", gate_hook=False)
    assert done.returncode != 0 and "gate hook" in done.stderr


def test_no_gate_means_no_gate_run(world):
    assert world.verify().returncode == 0
    assert [line for line in world.lines() if line.startswith("gate")] == []


def test_hooks_get_one_artifact_directory_per_attempt_named_after_its_log(world):
    assert world.verify(gate="e2e/a.spec.ts").returncode == 0
    seen = world.artifact_dirs()
    assert len(seen) == 2 and seen[0] == seen[1]
    log = next(Path(world.calls.parent / "logs").glob("*-t.log"))
    assert seen[0] == str(log.with_name(log.stem + "-artifacts"))


def test_a_passing_attempt_leaves_no_artifact_directory(world):
    assert world.verify(gate="e2e/a.spec.ts", write="trace.zip").returncode == 0
    assert not Path(world.artifact_dirs()[0]).exists()


def test_a_failing_attempt_keeps_what_its_hooks_wrote_and_names_it_in_the_failure(world):
    Path(f"{world.fail}-gate").touch()
    done = world.verify(gate="e2e/a.spec.ts", write="trace.zip")
    kept = Path(world.artifact_dirs()[0])
    assert done.returncode != 0
    assert (kept / "trace.zip").read_text() == "trace\n"
    assert f"Test output kept in {kept}" in done.stderr


def test_a_failing_attempt_whose_hooks_wrote_nothing_leaves_no_directory_or_mention(world):
    Path(f"{world.fail}-verify").touch()
    done = world.verify()
    assert done.returncode != 0
    assert not Path(world.artifact_dirs()[0]).exists()
    assert "Test output kept" not in done.stderr


# --- the run record (#724) ---------------------------------------------------------------------

FIELDS = ["type", "id", "tag", "issue", "pr", "by", "scope", "commit", "tree", "dirty", "rc", "finished", "command"]
TIME = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"


def test_a_run_appends_one_record_with_the_fields_and_types(world):
    done = world.verify(VERIFY_RUN_ID="run-1:a.b", VERIFY_ISSUE="7", VERIFY_PR="9", VERIFY_BY="runner")
    (record,) = world.records()
    assert list(record) == FIELDS
    assert {**record, "finished": ""} == {"type": "run", "id": "run-1:a.b", "tag": "t", "issue": "7", "pr": "9", "by": "runner",
                                          "scope": "checks", "commit": "", "tree": "", "dirty": "", "rc": 0, "finished": "",
                                          "command": "verify_hook"}
    assert str(world.verify_hook) not in record["command"]
    assert re.match(TIME, record["finished"]) and done.returncode == 0


def test_the_run_record_captures_the_ci_command_safely_json_encoded(world):
    ci = 'printf \'%s\\n\' "quoted \\"value\\""\ntrue'
    done = world.verify(verify_hook=False, ci=ci)
    (record,) = world.records()
    assert done.returncode == 0 and record["command"] == ci


def test_defaults_and_invalid_values_are_normalised(world):
    world.verify(VERIFY_RUN_ID="bad id!", VERIFY_ISSUE="7x", VERIFY_PR="", VERIFY_BY="somebody", VERIFY_SKIP_CHECKS="1")
    (record,) = world.records()
    assert record["id"] != "bad id!" and "-t-" in record["id"]
    assert (record["issue"], record["pr"], record["by"], record["scope"]) == ("", "", "agent", "gate-only")
    assert "command" not in record


def test_a_red_run_records_its_exit_code_as_an_integer(world):
    Path(f"{world.fail}-verify").touch()
    done = world.verify()
    (record,) = world.records()
    assert isinstance(record["rc"], int) and record["rc"] == done.returncode != 0


def test_a_git_worktree_records_its_starting_commit_tree_and_dirt(world):
    wt = world.calls.parent / "wt"
    head = init_empty_repo(wt)
    world.verify()
    (wt / "new.txt").write_text("x\n")
    world.verify()
    clean, dirty = world.records()
    tree = git_with_identity(wt, "rev-parse", "HEAD^{tree}")
    assert (clean["commit"], clean["tree"], clean["dirty"]) == (head, tree, "no")
    assert (dirty["commit"], dirty["dirty"]) == (head, "yes")


def test_the_record_describes_the_start_even_when_the_checks_move_head_and_leave_files(world):
    wt = world.calls.parent / "wt"
    head = init_empty_repo(wt)
    tree = git_with_identity(wt, "rev-parse", "HEAD^{tree}")
    world.verify(verify_hook=False, ci='echo x > moved.txt && git add moved.txt && '
                                       'git -c user.name=t -c user.email=t@example.invalid commit -q -m moved && touch junk.txt')
    (record,) = world.records()
    assert git_with_identity(wt, "rev-parse", "HEAD") != head and (wt / "junk.txt").exists()
    assert git_with_identity(wt, "rev-parse", "HEAD^{tree}") != tree
    assert (record["commit"], record["tree"], record["dirty"]) == (head, tree, "no")


def shim(tmp_path, name, body):
    """A directory first on PATH whose NAME runs BODY; returns the PATH value."""
    tools = tmp_path / f"shim-{name}"
    tools.mkdir()
    hook(tools / name, body)
    return f"{tools}:{os.environ['PATH']}"


@pytest.mark.parametrize("args", [[], ["/nonexistent", "origin/main"]])
def test_an_argument_refusal_writes_no_record(world, args):
    done = subprocess.run([str(world.calls.parent / "bin" / "verify.sh"), *args], capture_output=True, text=True,
                          env={**os.environ, "LOGS": str(world.calls.parent / "logs")})
    assert done.returncode == 2 and "usage: verify.sh WORKTREE BASE" in done.stderr
    assert world.records() == []


def test_a_bad_tag_writes_no_record(world):
    done = world.verify(VERIFY_TAG="bad tag")
    assert done.returncode == 2 and "invalid VERIFY_TAG" in done.stderr and world.records() == []


def test_a_failed_append_changes_neither_the_exit_code_nor_the_daily_line(world):
    logs = world.calls.parent / "logs"
    clean = world.verify()
    (logs / "verify-records.jsonl").unlink()
    (logs / "verify-records.jsonl").mkdir()
    broken = world.verify()
    assert (broken.returncode, broken.stderr) == (clean.returncode, clean.stderr)
    assert len(runner_log(logs).splitlines()) == 2


def test_a_torn_tail_stays_on_its_own_line(world):
    path = world.calls.parent / "logs" / "verify-records.jsonl"
    path.parent.mkdir()
    path.write_text('{"type": "run", "id": "to')
    world.verify()
    lines = path.read_text().split("\n")
    assert lines[0] == '{"type": "run", "id": "to' and json.loads(lines[1])["type"] == "run" and lines[2] == ""


def test_a_tail_ending_in_a_nul_byte_counts_as_a_torn_tail(world):
    path = world.calls.parent / "logs" / "verify-records.jsonl"
    path.parent.mkdir()
    path.write_bytes(b'{"type": "run"\x00')
    world.verify()
    first, second, last = path.read_bytes().split(b"\n")
    assert first == b'{"type": "run"\x00' and json.loads(second)["type"] == "run" and last == b""


@pytest.mark.parametrize("command", ["tail", "od"])
def test_a_failed_tail_check_skips_the_record_without_changing_the_run(world, tmp_path, command):
    path = world.calls.parent / "logs" / "verify-records.jsonl"
    path.parent.mkdir()
    path.write_text('{"type": "run", "id": "to')
    done = world.verify(path=shim(tmp_path, command, "exit 1\n"))
    assert done.returncode == 0 and done.stderr == ""
    assert path.read_text() == '{"type": "run", "id": "to'


def test_a_failed_timestamp_skips_the_record_silently(world, tmp_path):
    real = shutil.which("date")
    done = world.verify(path=shim(tmp_path, "date", f'case "$*" in *-u*) echo date-diagnostic >&2; exit 1;; esac\nexec {real} "$@"\n'))
    assert done.returncode == 0 and "date-diagnostic" not in done.stderr + done.stdout
    assert world.records() == []


def test_concurrent_runs_leave_only_whole_json_lines(world):
    root = world.calls.parent
    env = {**os.environ, "LOGS": str(root / "logs"), "VERIFY_TAG": "t", "CI_COMMAND": "true", "E2E_GATE": ""}
    procs = [subprocess.Popen([str(root / "bin" / "verify.sh"), str(root / "wt"), "b"], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(12)]
    assert [proc.wait() for proc in procs] == [0] * 12
    assert len(world.records()) == 12


def test_without_flock_nothing_is_written_and_the_run_is_unchanged(world, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "env", "date", "mkdir", "rm", "rmdir", "cat", "tr", "sed", "grep", "tail", "git", "mktemp", "sh", "dirname"):
        if found := shutil.which(name):
            (tools / name).symlink_to(found)
    done = world.verify(path=str(tools))
    assert done.returncode == 0 and "verify.sh: flock not found; verify record not written" in done.stderr
    assert world.records() == [] and "verify tag=t rc=0" in runner_log(tmp_path / "logs")
