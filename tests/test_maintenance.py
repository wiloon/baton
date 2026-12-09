"""baton.maintenance: the drain flag, its admission lock and every work starter's check (#59).

Everything goes through the production commands with isolated state, a controlled clock for
expiry and real flock contention from independent file descriptors."""
from conftest import runner_log_files
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

import pytest

from baton import bootstrap, maintenance, migrate, nightly, notify
from baton import retrospectives as retro

ROOT = Path(__file__).resolve().parents[1]
APP_LOCK = "repos/acme/app/lock"
WORK_LOCKS = [APP_LOCK, "repos/gone/repo/lock", "housekeeping.lock", "scan.lock", "retrospectives/worker.lock"]


class Host:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        self.state, self.logs = tmp_path / "state", tmp_path / "logs"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        text = (ROOT / "config.example.toml").read_text()
        for key in ("state", "logs", "ctx", "clones", "wt_root"):
            text = re.sub(rf'(?m)^{key} = .*$', f'{key} = "{tmp_path / key}"', text)
        text = re.sub(r'(?m)^path_prefix = .*$', f'path_prefix = ["{self.bin}"]', text)
        self.hook = tmp_path / "nightly-hook"
        self.hook_ran = tmp_path / "hook-ran"
        self.hook.write_text(f"#!/bin/sh\ntouch {self.hook_ran}\n")
        self.hook.chmod(0o755)
        text = re.sub(r'(?m)^nightly_hook = .*$', f'nightly_hook = "{self.hook}"', text)
        self.text = text
        self.config = tmp_path / "config.toml"
        self.config.write_text(text)
        self.gh_calls = tmp_path / "gh-calls"
        (self.bin / "gh").write_text(f'#!/bin/sh\necho "$@" >> {self.gh_calls}\necho "[]"\n')
        (self.bin / "gh").chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        self.clock = [1_000_000.0]
        monkeypatch.setattr(maintenance, "now", lambda: self.clock[0])
        monkeypatch.setattr(maintenance, "POLL", 0.02)
        self.state.mkdir()
        self.logs.mkdir()

    def maint(self, *args):
        return maintenance.main(["--config", str(self.config), *args])

    def runner_log(self):
        return "".join(path.read_text() for path in runner_log_files(self.logs))

    def hold(self, name):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        file = open(path, "a")
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return file

    def flag(self):
        return json.loads((self.state / "maintenance").read_text())


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def release_later(file, delay, before=None):
    def go():
        time.sleep(delay)
        if before:
            before()
        fcntl.flock(file, fcntl.LOCK_UN)
        file.close()
    thread = threading.Thread(target=go)
    thread.start()
    return thread


def run_thread(target):
    box = {}
    thread = threading.Thread(target=lambda: box.update(rc=target()))
    thread.start()
    return thread, box


# --- the command ------------------------------------------------------------------------

def test_on_status_and_off(host, capsys):
    assert host.maint("on", "--reason", "deploy v1", "--ttl", "10m") == 0
    assert host.flag()["reason"] == "deploy v1"
    assert host.flag()["expires"] == host.clock[0] + 600
    assert not list(host.state.glob("*.tmp"))
    capsys.readouterr()
    assert host.maint("status") == 0
    out = capsys.readouterr().out
    assert "maintenance: on" in out and "deploy v1" in out
    assert ("repository lock acme/app: free\nnightly lock acme/app: free\nhousekeeping lock: free\nscan lock: free\n"
            "retrospectives lock: free\n") in out
    assert host.maint("off") == 0
    assert host.maint("off") == 0
    assert not (host.state / "maintenance").exists()
    assert (host.state / "maintenance.lock").exists()
    capsys.readouterr()
    assert host.maint("status") == 0
    assert "maintenance: off" in capsys.readouterr().out


@pytest.mark.parametrize("name, label", [
    (APP_LOCK, "repository lock acme/app"), ("repos/gone/repo/lock", "repository lock gone/repo"),
    ("housekeeping.lock", "housekeeping lock"), ("scan.lock", "scan lock"),
    ("retrospectives/worker.lock", "retrospectives lock"),
])
def test_status_reports_each_work_lock_independently(host, capsys, name, label):
    with host.hold(name):
        host.maint("status")
        out = capsys.readouterr().out
    assert f"{label}: held" in out and out.count(": held") == 1
    labels = [line.rsplit(":", 1)[0] for line in out.splitlines() if " lock" in line]
    gone = ["repository lock gone/repo"] if "gone" in name else []   # sorted, with the configured one
    assert labels == ["repository lock acme/app", *gone, "nightly lock acme/app", "housekeeping lock", "scan lock",
                      "retrospectives lock"]


NIGHT_APP, NIGHT_GONE = "repos/acme/app/nightly.lock", "repos/gone/repo/nightly.lock"


@pytest.mark.parametrize("name, label", [(NIGHT_APP, "nightly lock acme/app"), (NIGHT_GONE, "nightly lock gone/repo")])
def test_status_lists_a_held_nightly_lock_configured_or_not(host, capsys, name, label):
    with host.hold(name):
        host.maint("status")
        out = capsys.readouterr().out
    assert f"{label}: held" in out and out.count(": held") == 1


def test_status_has_no_nightly_line_without_a_hook_or_a_file(host, capsys):
    host.config.write_text(re.sub(r'(?m)^nightly_hook = .*$', 'nightly_hook = ""', host.text))
    host.maint("status")
    assert "nightly lock" not in capsys.readouterr().out
    (host.state / NIGHT_GONE).parent.mkdir(parents=True)
    (host.state / NIGHT_GONE).touch()
    host.maint("status")
    assert "nightly lock gone/repo: free" in capsys.readouterr().out


@pytest.mark.parametrize("name", [NIGHT_APP, NIGHT_GONE])
def test_a_held_nightly_lock_blocks_the_drain_migrate_and_preflight(host, monkeypatch, name):
    (host.state / "checkpoint-123").write_text("old\n")
    with host.hold(name):
        assert host.maint("on", "--wait", "--timeout", "1s") == 75
        assert maintenance.take_all(host.state, ["acme/app"], nightly=["acme/app"]) is None
        assert migrate.main(["acme/app", "--config", str(host.config)]) == 75
        assert bootstrap.main(["--config", str(host.config), "--preflight"]) == 75
    assert (host.state / "checkpoint-123").exists()
    host.maint("off")
    assert host.maint("on", "--wait", "--timeout", "5s") == 0
    host.maint("off")
    with maintenance.admission(host.state):
        locks = maintenance.take_all(host.state, ["acme/app"], nightly=["acme/app"])
    assert locks is not None
    locks.close()
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0))  # the agent checks
    assert bootstrap.main(["--config", str(host.config), "--preflight"]) == 0


@pytest.mark.parametrize("bad", ["0s", "-5m", "1.5h", "2d", "h", "10", ""])
def test_durations_are_positive_integers_with_a_unit(host, bad):
    with pytest.raises(SystemExit) as error:
        host.maint("on", "--ttl", bad)
    assert error.value.code == 2
    assert not (host.state / "maintenance").exists()


def test_default_ttl_is_two_hours(host):
    host.maint("on")
    assert host.flag()["expires"] == host.clock[0] + 7200


def test_on_starts_the_ttl_after_queued_publication(host, monkeypatch):
    gate = host.hold("maintenance.lock")
    queued = threading.Event()
    flock = fcntl.flock

    def observe(file, operation):
        if Path(file.name).name == "maintenance.lock":
            queued.set()
        return flock(file, operation)

    monkeypatch.setattr(fcntl, "flock", observe)
    waiter, box = run_thread(lambda: host.maint("on", "--ttl", "1s"))
    try:
        assert queued.wait(5)
        host.clock[0] += 10
    finally:
        gate.close()
        waiter.join(5)
    assert box["rc"] == 0
    assert host.flag()["expires"] == 1_000_011


def test_an_expired_flag_is_off_and_a_malformed_one_lasts_the_default_ttl(host, capsys):
    host.maint("on", "--ttl", "1m")
    host.clock[0] += 61
    capsys.readouterr()
    host.maint("status")
    assert "maintenance: off" in capsys.readouterr().out
    path = host.state / "maintenance"
    path.write_text("not json")
    os.utime(path, (host.clock[0], host.clock[0]))
    host.clock[0] += 7199
    host.maint("status")
    out = capsys.readouterr().out
    assert "maintenance: on" in out and "invalid flag" in out
    host.clock[0] += 2
    host.maint("status")
    assert "maintenance: off" in capsys.readouterr().out
    path.write_text(json.dumps({"reason": "no expiry"}))
    os.utime(path, (host.clock[0], host.clock[0]))
    host.maint("status")
    assert "invalid flag" in capsys.readouterr().out


# --- waiting for the drain ---------------------------------------------------------------

@pytest.mark.parametrize("name", WORK_LOCKS)
def test_wait_returns_only_after_the_holder_releases(host, name):
    held = host.hold(name)
    released = []
    thread = release_later(held, 0.4, before=lambda: released.append(True))
    started = time.monotonic()
    assert host.maint("on", "--wait", "--timeout", "30s", "--reason", "deploy") == 0
    assert released and time.monotonic() - started >= 0.35
    thread.join()
    assert host.flag()["reason"] == "deploy"


@pytest.mark.parametrize("name", WORK_LOCKS)
def test_wait_timeout_exits_75_and_leaves_the_flag(host, name, monkeypatch):
    held = host.hold(name)
    ticks = iter(range(100))
    monkeypatch.setattr(maintenance, "monotonic", lambda: next(ticks) * 0.5)
    assert host.maint("on", "--wait", "--timeout", "1s", "--ttl", "5m", "--reason", "deploy") == 75
    assert host.flag()["reason"] == "deploy"
    assert host.flag()["expires"] == host.clock[0] + 1 + 300
    held.close()


def test_wait_does_not_refresh_after_a_late_release(host, monkeypatch):
    held = host.hold(APP_LOCK)
    elapsed = [0.0]
    monkeypatch.setattr(maintenance, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(maintenance, "POLL", 2)

    delays = []

    def release_after_deadline(delay):
        delays.append(delay)
        elapsed[0] = 1.1
        host.clock[0] += 1.1
        held.close()

    monkeypatch.setattr(maintenance.time, "sleep", release_after_deadline)
    with held:
        assert host.maint("on", "--wait", "--timeout", "1s", "--ttl", "5m") == 75
    assert delays == [1.0]
    assert host.flag()["expires"] == 1_000_301


def test_wait_times_out_while_admission_is_held(host, monkeypatch):
    elapsed = [0.0]
    delays = []
    gates = []
    monkeypatch.setattr(maintenance, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(maintenance, "POLL", 0.6)

    def elapse(delay):
        if not gates:
            gates.append(host.hold("maintenance.lock"))
        delays.append(delay)
        elapsed[0] += delay

    monkeypatch.setattr(maintenance.time, "sleep", elapse)
    with host.hold(APP_LOCK):
        waiter, box = run_thread(lambda: host.maint("on", "--wait", "--timeout", "1s", "--ttl", "5m"))
        try:
            waiter.join(5)
            assert box.get("rc") == 75
            assert delays == [0.6, 0.4]
            assert host.flag()["expires"] == 1_000_301
        finally:
            for gate in gates:
                gate.close()
            waiter.join(5)


def test_wait_keeps_the_flag_active_and_restarts_the_ttl_when_the_drain_ends(host, capsys):
    tick = ["--config", str(host.config)]
    held = host.hold(APP_LOCK)
    waiter, box = run_thread(lambda: host.maint("on", "--wait", "--timeout", "2h", "--ttl", "10s", "--reason", "deploy"))
    try:
        publication = host.state / "maintenance"
        deadline = time.monotonic() + 5
        while not publication.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert publication.exists()
        host.clock[0] += 5000
        assert host.maint("status") == 0
        status = capsys.readouterr().out
        assert "maintenance: on" in status and "repository lock acme/app: held" in status
        assert "(in 2210s)" in status
        assert bootstrap.main(tick) == 0
        assert host.runner_log().count("maintenance (deploy)") == 1
        assert waiter.is_alive()
    finally:
        held.close()
        waiter.join(5)
    assert box["rc"] == 0
    assert host.flag()["expires"] == host.clock[0] + 10
    assert host.maint("status") == 0
    status = capsys.readouterr().out
    assert "maintenance: on" in status and "repository lock acme/app: free" in status
    assert "(in 10s)" in status
    assert bootstrap.main(tick) == 0
    assert host.runner_log().count("maintenance (deploy)") == 2
    assert not host.gh_calls.exists()


def test_a_waiter_leaves_a_later_request_intact(host):
    held = host.hold(APP_LOCK)
    waiter, box = run_thread(lambda: host.maint("on", "--wait", "--timeout", "30s", "--reason", "old"))
    time.sleep(0.2)
    host.maint("on", "--reason", "new")
    fcntl.flock(held, fcntl.LOCK_UN)
    waiter.join()
    assert box["rc"] == 75
    assert host.flag()["reason"] == "new"
    assert host.flag()["expires"] == host.clock[0] + 7200


def test_a_waiter_does_not_recreate_a_cleared_flag(host):
    held = host.hold(APP_LOCK)
    waiter, box = run_thread(lambda: host.maint("on", "--wait", "--timeout", "30s"))
    time.sleep(0.2)
    host.maint("off")
    fcntl.flock(held, fcntl.LOCK_UN)
    waiter.join()
    assert box["rc"] == 75
    assert not (host.state / "maintenance").exists()


# --- the starters ------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [[], ["123"], ["--chain", "1"], ["--repo", "acme/app", "pr", "5"]])
def test_an_active_flag_skips_every_tick_without_github_calls(host, argv):
    host.config.write_text(host.text.replace("paused = false", "paused = true"))
    host.maint("on", "--reason", "deploy v2")
    assert bootstrap.main(["--config", str(host.config), *argv]) == 0
    assert "maintenance (deploy v2)" in host.runner_log()
    assert "paused" not in host.runner_log()
    assert not host.gh_calls.exists()
    assert not (host.state / APP_LOCK).exists() or fcntl_free(host.state / APP_LOCK)


def test_a_scheduled_tick_does_not_launch_enabled_telemetry_in_maintenance(host):
    (host.bin / "telemetry-enabled").touch()
    marker = host.root / "telemetry-ran"
    (host.bin / "telemetry.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    assert host.maint("on", "--reason", "deploy") == 0
    assert bootstrap.main(["--config", str(host.config)]) == 0
    assert "maintenance (deploy)" in host.runner_log()
    assert not marker.exists()


def fcntl_free(path):
    with open(path, "a") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return True


def test_a_starter_queued_at_admission_sees_a_flag_published_meanwhile(host):
    gate = host.hold("maintenance.lock")
    starter, box = run_thread(lambda: bootstrap.main(["--config", str(host.config)]))
    time.sleep(0.3)
    assert starter.is_alive()
    maintenance.write_flag(host.state, maintenance.now() + 600, "late", "x")
    fcntl.flock(gate, fcntl.LOCK_UN)
    starter.join()
    assert box["rc"] == 0
    assert "maintenance (late)" in host.runner_log()
    assert not host.gh_calls.exists()


def test_the_first_tick_after_expiry_removes_the_flag_and_proceeds(host):
    git_calls = host.root / "git-calls"
    git = host.bin / "git"
    git.write_text(f'#!/bin/sh\necho "$@" >> {git_calls}\n')
    git.chmod(0o755)
    host.maint("on", "--ttl", "1m")
    host.clock[0] += 61
    assert bootstrap.main(["--config", str(host.config)]) == 0
    log = host.runner_log()
    assert "maintenance expired" in log
    assert "maintenance (" not in log
    assert f"-C {host.root / 'clones/acme/app'} fetch -q --prune origin" in git_calls.read_text()
    assert not (host.state / "maintenance").exists()


def test_retrospectives_leaves_expiry_for_status_and_the_next_tick(host, capsys):
    assert host.maint("on", "--ttl", "1s", "--reason", "deploy v5") == 0
    assert host.maint("status") == 0
    expiry = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("expires:"))
    host.clock[0] += 2
    assert retro.main(["--config", str(host.config), "catch-up"]) == 0
    assert lines(capsys)[0]["state"] == "idle"
    assert host.maint("status") == 0
    status = capsys.readouterr().out
    assert "maintenance: off" in status
    assert "reason: deploy v5" in status
    assert expiry.removesuffix(" (in 1s)") + " (expired)" in status
    assert (host.state / "maintenance").exists()

    host.config.write_text(host.text.replace("paused = false", "paused = true"))
    assert bootstrap.main(["--config", str(host.config)]) == 0
    assert not (host.state / "maintenance").exists()
    assert "maintenance expired" in host.runner_log()


@pytest.mark.parametrize("payload", [
    b"garbage",
    b"\xff",
    b'{"expires": 2000000, "reason": 42}',
    b'{"expires": ' + b'9' * 400 + b', "reason": "deploy"}',
    b'{"expires": 1e100, "reason": "deploy"}',
])
def test_a_malformed_flag_skips_ticks_for_the_fallback_window(host, capsys, payload):
    path = host.state / "maintenance"
    path.write_bytes(payload)
    os.utime(path, (host.clock[0], host.clock[0]))
    host.clock[0] += 7199
    assert host.maint("status") == 0
    status = capsys.readouterr().out
    assert "maintenance: on" in status and "reason: invalid flag" in status
    assert "(in 1s)" in status
    assert bootstrap.main(["--config", str(host.config)]) == 0
    assert "maintenance (invalid flag)" in host.runner_log()
    host.clock[0] += 2
    assert host.maint("status") == 0
    assert "maintenance: off" in capsys.readouterr().out
    host.config.write_text(host.text.replace("paused = false", "paused = true"))
    assert bootstrap.main(["--config", str(host.config)]) == 0
    assert "maintenance expired" in host.runner_log()
    assert not path.exists()


def test_nightly_skips_before_any_worktree_or_hook(host, monkeypatch):
    host.maint("on", "--reason", "deploy v3")
    logged = []
    monkeypatch.setattr(notify, "log", logged.append)
    monkeypatch.setattr(nightly.subprocess, "run", lambda *a, **k: pytest.fail("git or hook ran"))
    assert nightly.main(["--config", str(host.config)]) == 0
    assert any("maintenance (deploy v3)" in line for line in logged)
    assert not host.hook_ran.exists()


def test_a_busy_repository_lock_is_not_a_maintenance_skip_for_nightly(host):
    held = host.hold(APP_LOCK)
    assert nightly.main(["--config", str(host.config)]) == nightly.BUSY
    held.close()


def test_wait_finishes_within_one_step_of_a_busy_tick(host):
    """#337: a tick double that would start a second step stops after draining; --wait then returns."""
    from types import SimpleNamespace
    from baton import tick as tick_mod
    steps = []
    lock = host.hold(APP_LOCK)

    def tick_body():
        steps.append("step1")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (host.state / "maintenance").exists():
            time.sleep(0.02)
        stand = SimpleNamespace(runner_state=host.state)
        stand.log = lambda msg: steps.append(msg)
        stand.draining = lambda: tick_mod.Tick.draining(stand)
        if tick_mod.Tick.stop_if_draining(stand) is not None:
            steps.append("drained")
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            return
        steps.append("step2")
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()

    worker = threading.Thread(target=tick_body)
    worker.start()
    deadline = time.monotonic() + 5
    while "step1" not in steps and time.monotonic() < deadline:
        time.sleep(0.01)
    assert host.maint("on", "--wait", "--timeout", "5s", "--ttl", "1m", "--reason", "reboot") == 0
    worker.join(5)
    assert steps == ["step1", "maintenance (reboot): tick stops before the next item", "drained"]


def lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


@pytest.mark.parametrize("command", [["catch-up"], ["episode", "7d6d2b8e-5e8f-4f43-a0d0-4a1d5a2d6f10"]])
@pytest.mark.parametrize("override", [False, True])
def test_retrospectives_report_maintenance_and_do_nothing(host, command, override, capsys, monkeypatch):
    host.maint("on", "--reason", "deploy v4")
    monkeypatch.setattr(retro, "Ledger", lambda *a: pytest.fail("analysis started"))
    args = ["--config", str(host.config)]
    if override:
        args += ["--work-state", str(host.root / "journal")]
    capsys.readouterr()
    assert retro.main([*args, *command]) == 0
    assert lines(capsys) == [{"reason": "deploy v4", "state": "maintenance"}]
    assert not (host.state / "retrospectives" / "reports").exists()
    assert not (host.root / "journal" / "reports").exists()


def test_a_separate_source_ignores_the_flag(host, capsys):
    host.maint("on", "--reason", "deploy")
    other = host.root / "offline"
    other.mkdir()
    capsys.readouterr()
    assert retro.main(["--config", str(host.config), "--state", str(other), "catch-up"]) == 0
    assert lines(capsys)[0]["state"] != "maintenance"


def test_a_work_state_override_still_takes_the_default_worker_lock(host, capsys):
    held = host.hold("retrospectives/worker.lock")
    assert retro.main(["--config", str(host.config), "--work-state", str(host.root / "journal"), "catch-up"]) == 0
    assert lines(capsys)[0]["state"] == "busy"
    held.close()


# --- migrate -----------------------------------------------------------------------------

def test_migrate_acquires_its_lock_while_the_flag_is_active_and_keeps_global_files(host):
    host.maint("on", "--reason", "deploy")
    before = (host.state / "maintenance").read_bytes()
    (host.state / "checkpoint-123").write_text("old\n")
    assert migrate.main(["acme/app", "--config", str(host.config)]) == 0
    assert (host.state / "maintenance").read_bytes() == before
    assert (host.state / "maintenance.lock").exists()
    assert not (host.state / "checkpoint-123").exists()
    assert (host.state / "repos" / "acme" / "app" / "checkpoint-123").exists()


@pytest.mark.parametrize("name", WORK_LOCKS[:-1])   # not the retrospectives worker's
def test_migrate_still_reports_a_busy_pipeline(host, capsys, name):
    (host.state / "checkpoint-123").write_text("old\n")
    with host.hold(name):
        assert migrate.main(["acme/app", "--config", str(host.config)]) == 75
    assert (host.state / "checkpoint-123").exists()
    assert migrate.main(["acme/app", "--config", str(host.config)]) == 0   # none left held


@pytest.mark.parametrize("work_lock", [APP_LOCK, "retrospectives/worker.lock"])
def test_migrate_waits_for_a_collectors_probe_without_reporting_a_busy_pipeline(host, monkeypatch, work_lock):
    spec = importlib.util.spec_from_file_location("maintenance_telemetry", ROOT / "bin/telemetry.py")
    telemetry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(telemetry)
    monkeypatch.setattr(telemetry, "unit_state", lambda *args, **kwargs: (1, 1, 0))
    assert host.maint("on", "--wait") == 0
    (host.state / work_lock).parent.mkdir(parents=True, exist_ok=True)
    (host.state / work_lock).touch()   # telemetry probes the lock files on disk
    metrics = host.root / "metrics"
    ledger = telemetry.Ledger(host.state)
    probe_held, resume_probe = threading.Event(), threading.Event()
    flock = fcntl.flock
    probe_path = host.state / work_lock
    gate_path = host.state / "maintenance.lock"

    def contend(file, operation):
        path = Path(file.name)
        if path == gate_path and threading.current_thread() is threading.main_thread():
            try:
                return flock(file, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                # Migrate has reached the gate while collection still owns the work-lock probe.
                resume_probe.set()
        result = flock(file, operation)
        if path == probe_path and operation == fcntl.LOCK_EX | fcntl.LOCK_NB and not probe_held.is_set():
            probe_held.set()
            assert resume_probe.wait(5)
        return result

    monkeypatch.setattr(fcntl, "flock", contend)
    collector, _ = run_thread(lambda: telemetry.collect(ledger, host.config, metrics))
    try:
        assert probe_held.wait(5)
        assert migrate.main(["acme/app", "--config", str(host.config)]) == 0
        assert resume_probe.is_set()
    finally:
        resume_probe.set()
        collector.join(5)
    assert "baton_state_collect_success 1" in metrics.read_text()


def test_the_flag_files_are_not_legacy_state(host):
    host.maint("on")
    assert migrate.pending(maintenance_config(host)) == ""


def maintenance_config(host):
    from baton.config import load
    return load(host.config)


def test_the_tick_sees_the_flag_not_a_legacy_state_error(host, capsys):
    host.maint("on", "--reason", "deploy")
    capsys.readouterr()
    assert bootstrap.main(["--config", str(host.config)]) == 0
    assert "Single-repository" not in capsys.readouterr().err


def test_preflight_reports_a_busy_pipeline_while_a_repository_lock_is_held(host, capsys):
    with host.hold(APP_LOCK):
        assert bootstrap.main(["--config", str(host.config), "--preflight"]) == 75
    assert "Pipeline is busy" in capsys.readouterr().err


def test_a_tick_finds_its_repository_busy_while_the_nightly_hook_runs(host):
    started, release = host.root / "hook-started", host.root / "hook-release"
    host.hook.write_text(f"#!/bin/sh\ntouch {started}\nwhile [ ! -e {release} ]; do sleep 0.05; done\n")
    clone, origin = host.root / "clones/acme/app", host.root / "origin"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main", str(origin)], check=True)
    subprocess.run([*git, "-C", str(origin), "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    subprocess.run([*git, "clone", "-q", str(origin), str(clone)], check=True)
    night, box = run_thread(lambda: nightly.main(["--config", str(host.config)]))
    try:
        deadline = time.monotonic() + 20
        while not started.exists() and night.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists()
        assert bootstrap.main(["--config", str(host.config)]) == 0
        assert "busy (another tick holds the lock)" in host.runner_log()
        assert not host.gh_calls.exists()
    finally:
        release.touch()
        night.join(20)
    assert box["rc"] == 0


def test_main_is_busy_when_an_earlier_night_of_the_repository_still_runs(host):
    with host.hold(NIGHT_APP):
        assert nightly.main(["--config", str(host.config)]) == nightly.BUSY
    assert not host.hook_ran.exists() and "nightly lock busy; skipped tonight" in host.runner_log()


def test_nightly_exclusive_is_a_boolean_that_defaults_to_true(host):
    from baton.config import load
    assert load(host.config).repos[0].nightly_exclusive is True
    host.config.write_text(re.sub(r'(?m)^nightly_exclusive = .*$', 'nightly_exclusive = false', host.text))
    assert load(host.config).repos[0].nightly_exclusive is False
    assert bootstrap.main(["--config", str(host.config), "--validate"]) == 0


def test_readme_documents_the_command():
    text = (ROOT / "README.md").read_text()
    assert "python -m baton.maintenance" in text
    for word in ("--wait", "--timeout", "--ttl", "2h", "75"):
        assert word in text
