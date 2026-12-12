"""pr.call with a limit: an interrupted wait kills the whole `timeout` -> `gh` tree (#517)."""
import os
from pathlib import Path
import signal
import time

import pytest

from baton import pr

GH = '#!/bin/sh\necho $$ > "$GH_PID"\nsleep 20\n'


class Interrupt(BaseException):
    pass


def alive(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


def test_an_interrupted_limited_call_kills_gh_and_reaps_timeout(tmp_path, monkeypatch):
    fake = tmp_path / 'bin'
    fake.mkdir()
    (fake / 'gh').write_text(GH)
    (fake / 'gh').chmod(0o755)
    recorded = tmp_path / 'gh.pid'
    monkeypatch.setenv('PATH', f'{fake}:{os.environ["PATH"]}')
    monkeypatch.setenv('GH_PID', str(recorded))
    started = []
    real = pr.subprocess.Popen

    def popen(*args, **kwargs):
        process = real(*args, **kwargs)
        started.append((kwargs, process))
        return process
    monkeypatch.setattr(pr.subprocess, 'Popen', popen)

    def interrupt(*_):
        raise Interrupt
    previous = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        with pytest.raises(Interrupt):
            pr.call('api', 'x', limit=30)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    (kwargs, process), = started
    assert kwargs['start_new_session'] is True
    assert process.returncode is not None   # timeout was reaped
    pid = int(recorded.read_text())
    deadline = time.monotonic() + 2
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not alive(pid)
