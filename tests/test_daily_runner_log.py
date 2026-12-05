"""The daily runner log writers (#599): notify.append and bin/verify.sh write `runner-YYYY-MM-DD.log`
under the host's local date at the moment of each line."""
import multiprocessing
import os
from pathlib import Path
import subprocess
import time

from baton import notify
from test_verify import BIN, hook, world  # noqa: F401  the verify.sh harness


def _at(stamp, monkeypatch):
    fixed = time.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(notify.time, "localtime", lambda *a: fixed)


def test_a_line_goes_to_the_file_of_its_own_local_date_on_each_side_of_midnight(tmp_path, monkeypatch):
    _at("2026-12-05 23:59:59", monkeypatch)
    notify.append(tmp_path, "before")
    _at("2026-12-06 00:00:00", monkeypatch)
    notify.append(tmp_path, "after")
    assert (tmp_path / "runner-2026-12-05.log").read_text() == "2026-12-05 23:59:59 before\n"
    assert (tmp_path / "runner-2026-12-06.log").read_text() == "2026-12-06 00:00:00 after\n"
    assert not (tmp_path / "runner.log").exists()


def _write(args):
    logs, worker = args
    for number in range(60):
        notify.append(logs, f"worker {worker} line {number} " + "x" * 200)


def test_concurrent_processes_appending_within_a_second_leave_every_line_whole(tmp_path):
    with multiprocessing.get_context("fork").Pool(8) as pool:
        pool.map(_write, [(str(tmp_path), worker) for worker in range(8)])
    [log] = tmp_path.glob("runner-*.log")
    lines = log.read_text().splitlines()
    assert len(lines) == 480 and all(line.endswith("x" * 200) and " worker " in line for line in lines)
    assert len({line.split(" ", 2)[2] for line in lines}) == 480


def test_verify_sh_writes_its_summary_to_the_completion_date_and_keeps_output_in_the_repository_logs(world, tmp_path):
    shared, repo = tmp_path / "shared", tmp_path / "logs"
    shared.mkdir()
    fake = tmp_path / "fakebin"
    fake.mkdir()
    state = tmp_path / "clock"
    state.write_text("0")
    # `date` reads 23:59:59 on the 5th until the checks ran, then 00:00:01 on the 6th (epoch seconds stay real).
    (fake / "date").write_text(
        f'#!/bin/sh\n[ "$1" = +%s ] && exec /usr/bin/date +%s\n'
        f'if [ "$(cat {state})" = 1 ]; then at="2026-12-06 00:00:01"; else at="2026-12-05 23:59:59"; fi\n'
        'exec /usr/bin/date -d "$at" "$@"\n')
    (fake / "date").chmod(0o755)
    hook(world.verify_hook, f'echo 1 > "{state}"\n')
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "LOGS": str(repo), "RUNNER_LOGS": str(shared),
           "VERIFY_TAG": "t", "E2E_GATE": "", "CI_COMMAND": "", "VERIFY_HOOK": str(world.verify_hook), "GATE_HOOK": "",
           "RUNNER_LOG_LABEL": "[a/b]"}
    done = subprocess.run([str(BIN / "verify.sh"), str(tmp_path / "wt"), "origin/main"], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    assert (shared / "runner-2026-12-06.log").read_text().startswith("2026-12-06 00:00:01 [a/b] verify tag=t rc=0")
    assert not (shared / "runner-2026-12-05.log").exists()
    assert len(list(repo.glob("*-t.log"))) == 1       # the per-run output stays in the repository's directory
    assert not list(shared.glob("*-t.log"))


def test_a_failed_verification_still_reads_its_log_and_artifacts_after_a_retention_sweep(world, tmp_path):
    import datetime
    from baton import log_retention, verify_report
    from baton.config import LogRetention
    Path(f"{world.fail}-verify").touch()
    env = {**os.environ, "LOGS": str(tmp_path / "logs"), "VERIFY_TAG": "t", "E2E_GATE": "", "CI_COMMAND": "",
           "VERIFY_HOOK": str(world.verify_hook), "GATE_HOOK": "", "WRITE_ARTIFACT": "error-context.md"}
    done = subprocess.run([str(BIN / "verify.sh"), str(tmp_path / "wt"), "origin/main"], capture_output=True, text=True, env=env)
    assert done.returncode != 0
    # A size cap the run alone exceeds: its recent change, not its age, keeps the files.
    log_retention.sweep(tmp_path / "logs", tmp_path / "state", LogRetention(max_total_bytes=1), datetime.datetime.now())
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    report = verify_report.augment(done.stderr, ctx, "pr", 1)
    assert "Searchable copy of the full log" in report and "could not be copied" not in report
    assert "Artifacts:" in report and "error-context.md" in report


def test_verify_sh_without_a_shared_directory_writes_beside_its_logs(world, tmp_path):
    env = {**os.environ, "LOGS": str(tmp_path / "logs"), "VERIFY_TAG": "t", "E2E_GATE": "", "CI_COMMAND": "true",
           "VERIFY_HOOK": "", "GATE_HOOK": "", "RUNNER_LOGS": ""}
    done = subprocess.run([str(BIN / "verify.sh"), str(tmp_path / "wt"), "origin/main"], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    [daily] = (tmp_path / "logs").glob("runner-*.log")
    assert " verify tag=t rc=0 " in daily.read_text()
