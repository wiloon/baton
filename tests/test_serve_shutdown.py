"""`python -m baton serve` as a real process: SIGTERM exits at once, children outlive it (#517)."""
from conftest import runner_log
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from baton import serve
from test_serve import APP, CHILD, DRIVER, ONE, ROOT, TWO, World, setting, wait_for

GH = '#!/bin/sh\necho $$ > "$GH_PID"\nsleep 20\n'


class Supervised:
    """A real supervisor on DRIVER; `extra` is added to its environment."""
    def __init__(self, tmp_path, text=TWO, **extra):
        self.box, self.extra = tmp_path, extra
        (tmp_path / 'config.toml').write_text(text.replace('~/', f'{tmp_path}/home/'))
        (tmp_path / 'child.py').write_text(CHILD)
        self.logs = tmp_path / 'home/.local/state/baton/logs'
        self.status = tmp_path / 'home/.local/state/baton/serve.json'
        self.process = None

    def start(self):
        with open(self.box / 'serve.out', 'a') as out:
            self.process = subprocess.Popen([sys.executable, '-c', DRIVER, str(self.box)], cwd=ROOT,
                                            env={**os.environ, **self.extra}, stdout=out,
                                            stderr=subprocess.STDOUT, start_new_session=True)

    def release(self):
        (self.box / 'release').touch()

    def close(self):
        self.release()
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()

    def sigterm(self):
        """Seconds SIGTERM takes to end the supervisor, which must exit 0."""
        began = time.monotonic()
        os.kill(self.process.pid, signal.SIGTERM)
        assert self.process.wait(timeout=20) == 0
        return time.monotonic() - began

    def locks(self):
        return sorted((self.box / 'home/.local/state/baton/repos').glob('*/*/serve-child.*.lock'))


def held(path):
    """Whether another process holds the flock on PATH."""
    with open(path) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def alive(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


def test_sigterm_exits_within_two_seconds_and_the_child_runs_on_holding_its_lock(tmp_path):
    world = Supervised(tmp_path)
    world.start()
    try:
        wait_for((tmp_path / 'started-acme-app').exists)
        lock, = world.locks()
        assert held(lock)
        assert world.sigterm() < 2
        assert not (tmp_path / 'finished-acme-app').exists() and held(lock)
        assert 'serve: stopping, 1 running' in runner_log(world.logs)
        world.release()
        wait_for((tmp_path / 'finished-acme-app').exists)
        wait_for(lambda: not held(lock))
    finally:
        world.close()
    assert not list(tmp_path.glob('signalled-*'))
    assert not (tmp_path / 'started-acme-shop').exists()


def test_sigterm_during_the_listing_exits_within_two_seconds_and_kills_gh(tmp_path):
    fake = tmp_path / 'bin'
    fake.mkdir()
    (fake / 'gh').write_text(GH)
    (fake / 'gh').chmod(0o755)
    recorded = tmp_path / 'gh.pid'
    world = Supervised(tmp_path, PATH=f'{fake}:{os.environ["PATH"]}', GH_PID=str(recorded),
                       BATON_CONFIG=str(tmp_path / 'config.toml'))   # the listing resolves the default config
    world.start()
    try:
        wait_for(lambda: recorded.exists() and recorded.read_text().strip())
        pid = int(recorded.read_text())
        assert alive(pid)
        assert world.sigterm() < 2
        wait_for(lambda: not alive(pid), 2)
    finally:
        world.close()
    assert not world.locks()


def test_a_new_supervisor_starts_no_second_child_and_one_after_the_first_exits(tmp_path):
    world = Supervised(tmp_path, setting(ONE, 'poll_seconds', 10))
    started = tmp_path / 'started-acme-app'
    world.start()
    try:
        wait_for(started.exists)
        world.sigterm()
        started.unlink()
        world.start()
        wait_for(lambda: world.status.exists() and json.loads(world.status.read_text())['pid'] == world.process.pid)
        assert json.loads(world.status.read_text())['running'] == [APP]
        time.sleep(1)
        assert not started.exists()
        world.release()
        wait_for(started.exists, 40)   # due a poll after the old child's lock freed
    finally:
        world.close()


def test_sigterm_with_a_blocked_notifier_exits_within_two_seconds_and_says_what_was_dropped(tmp_path, monkeypatch):
    world = World(tmp_path, ONE)
    supervisor = serve.Supervisor(world.path, notifier=lambda *message: time.sleep(30))
    supervisor.config = world.config
    monkeypatch.setattr(supervisor, 'step', lambda: (supervisor.notify(APP, 'failing', 'x'), time.sleep(30)))
    monkeypatch.setattr(serve, 'Supervisor', lambda path: supervisor)
    previous = signal.getsignal(signal.SIGTERM)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
    began = time.monotonic()
    timer.start()
    try:
        assert serve.main(world.config) == 0
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, previous)
    assert time.monotonic() - began < 2
    assert 'serve: stopping, 1 notifications not sent' in world.log()
