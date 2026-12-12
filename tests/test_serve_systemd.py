"""The systemd boundary of `serve` (#517, ADR 0042): a real transient user service, a real scope.

Opt-in: skipped unless `systemctl --user is-system-running` succeeds and `systemd-run` exists, so CI
skips it. It starts and stops only units it names itself (`baton-test-serve-<unique>` and the scope of
its own fake tick)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest

from test_serve import APP, ONE, ROOT, wait_for


def user_manager():
    if not shutil.which('systemd-run') or not shutil.which('systemctl'):
        return False
    try:
        return subprocess.run(['systemctl', '--user', 'is-system-running'], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.skipif(not user_manager(), reason='needs a systemd user manager and systemd-run')

# The fake tick: holds only its inherited child lock until `release1`, then the work lock until `release2`.
TICK = '''import fcntl, os, pathlib, sys, time
box, work = pathlib.Path(sys.argv[1]), sys.argv[2]
with open(box / 'started', 'a') as file:
    file.write(f'{os.getpid()}\\n')
while not (box / 'release1').exists():
    time.sleep(0.05)
file = open(work, 'a')
fcntl.flock(file, fcntl.LOCK_EX)
(box / 'working').touch()
while not (box / 'release2').exists():
    time.sleep(0.05)
'''
# The real supervisor and entry point; only the child's command line is replaced.
SUPERVISOR = '''import sys
from baton import bootstrap, serve
box = sys.argv[1]
serve.command = lambda config, name, **kwargs: [sys.executable, box + '/tick.py', box, sys.argv[2]]
raise SystemExit(bootstrap.main(['--config', box + '/config.toml', 'serve']))
'''


def systemctl(*args, check=True):
    return subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=30, check=check)


def cgroup(pid):
    return Path(f'/proc/{pid}/cgroup').read_text()


def test_a_tick_outlives_a_restart_in_its_own_scope_and_holds_the_drain(tmp_path):
    state = tmp_path / 'home/.local/state/baton'
    (tmp_path / 'config.toml').write_text(ONE.replace('~/', f'{tmp_path}/home/'))
    (tmp_path / 'tick.py').write_text(TICK)
    (state / 'repos/acme/app').mkdir(parents=True)   # the repository lock `maintenance on --wait` watches
    unit = f'baton-test-serve-{uuid.uuid4().hex[:8]}'
    scope = None
    maintenance = [sys.executable, '-m', 'baton.maintenance', '--config', str(tmp_path / 'config.toml')]

    def drain(timeout):
        return subprocess.run([*maintenance, 'on', '--wait', '--timeout', timeout, '--reason', 'test'],
                              cwd=ROOT, capture_output=True, timeout=60).returncode

    subprocess.run(['systemd-run', '--user', '--quiet', '--unit', unit, '-p', 'KillMode=mixed',
                    '-p', f'WorkingDirectory={ROOT}', '-E', 'BATON_CHILD_SCOPES=1',
                    '-E', f'PATH={os.environ["PATH"]}', '--', sys.executable, '-c', SUPERVISOR, str(tmp_path),
                    str(state / 'repos/acme/app/lock')],
                   check=True, capture_output=True, timeout=30)
    try:
        wait_for((tmp_path / 'started').exists)
        pid = int((tmp_path / 'started').read_text().split()[0])
        where = cgroup(pid)
        assert 'baton-children.slice' in where and 'baton-child-acme-app-' in where and '.scope' in where
        assert unit not in where
        scope = where.strip().rsplit('/', 1)[1]
        first = json.loads((state / 'serve.json').read_text())['pid']

        began = time.monotonic()
        systemctl('restart', f'{unit}.service')
        assert time.monotonic() - began < 15
        os.kill(pid, 0)   # the tick survived the restart
        wait_for(lambda: json.loads((state / 'serve.json').read_text())['pid'] != first)
        assert json.loads((state / 'serve.json').read_text())['running'] == [APP]
        time.sleep(2)
        assert len((tmp_path / 'started').read_text().split()) == 1   # no second child for the repository

        (tmp_path / 'release1').touch()
        wait_for((tmp_path / 'working').exists)
        assert drain('1s') == 75   # not drained: the outliving tick holds its work lock
        (tmp_path / 'release2').touch()
        assert drain('30s') == 0
    finally:
        (tmp_path / 'release1').touch()
        (tmp_path / 'release2').touch()
        systemctl('stop', f'{unit}.service', check=False)
        if scope:
            systemctl('stop', scope, check=False)
