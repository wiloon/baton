"""Child locks, launchers and launch failures of the supervisor (#517)."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys

import pytest

from baton import bootstrap, migrate, serve, tick
from test_maintenance import APP_LOCK, Host, host  # noqa: F401  (a fixture)
from test_serve import APP, ONE, ROOT, SHOP_, TWO, World, setting


class Holder:
    """Child locks held by the test, as an old supervisor's children would hold them."""
    def __init__(self, world):
        self.world, self.files = world, []

    def hold(self, repo, n=1, pid=1):
        directory = self.world.state / 'repos' / repo
        directory.mkdir(parents=True, exist_ok=True)
        file = open(directory / f'serve-child.{pid}.{n}.lock', 'a')
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.files.append(file)
        return file

    def free(self, file):
        file.close()


@pytest.fixture
def holder(tmp_path):
    made = []

    def make(world):
        made.append(Holder(world))
        return made[-1]
    yield make
    for each in made:
        for file in each.files:
            file.close()


def lock_files(world):
    return sorted((world.state / 'repos').glob('*/*/serve-child.*.lock'))


def test_an_old_childs_lock_keeps_the_cap_across_a_restart(tmp_path, holder):
    world = World(tmp_path, TWO)
    old = holder(world).hold(APP)   # A's old child: its child lock, no work lock yet
    world.at(100, lambda: old.close())
    seen = []
    world.at(50, lambda: seen.append(world.status()['running']))
    starts = world.run(400)
    assert seen == [[APP]]
    first = starts[0]
    assert first[0] >= 100 and first[1] == SHOP_   # B or A by rotation once the slot is free
    assert not any(t < 100 for t, _ in starts)


def test_an_old_child_of_a_removed_repository_still_takes_a_slot(tmp_path, holder):
    world = World(tmp_path, TWO)
    gone = holder(world).hold('acme/gone')
    world.at(100, lambda: gone.close())
    seen = []
    world.at(50, lambda: seen.append(world.status()['running']))
    starts = world.run(300)
    assert seen == [['acme/gone']]
    assert starts and starts[0][0] >= 100


def test_a_repository_with_an_old_child_is_due_a_poll_after_its_lock_frees(tmp_path, holder):
    world = World(tmp_path, setting(ONE, 'poll_seconds', 10))
    old = holder(world).hold(APP)
    world.at(25, lambda: old.close())
    starts = world.run(200)
    assert starts[0][0] >= 25 + 10 - 1   # not at once: its exit code is unknown


def test_free_lock_files_are_removed_and_count_for_nothing(tmp_path, holder):
    world = World(tmp_path, ONE)
    stale = holder(world).hold(APP)
    stale.close()
    assert len(lock_files(world)) == 1
    world.plan = {APP: [(1000, 0)]}
    world.until = 1
    assert world.supervisor.step() is not None
    assert world.starts == [(0.0, APP)]   # started at once: the stale file did not count
    assert [path.name for path in lock_files(world)] == ['serve-child.' + str(os.getpid()) + '.1.lock']
    assert world.status()['running'] == [APP]


def test_a_child_is_started_under_its_own_exclusive_lock_in_the_repositorys_state_directory(tmp_path):
    world = World(tmp_path, ONE)
    seen = []
    plain = world.spawn

    def spawn(path, name, **kwargs):
        fd = kwargs['lock_fd']
        probe = os.open(f'/proc/self/fd/{fd}', os.O_RDWR)   # a second description of the same file
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        seen.append(Path(os.readlink(f'/proc/self/fd/{fd}')))
        return plain(path, name, **kwargs)
    world.supervisor.spawn = spawn
    world.plan = {APP: [(1000, 0)]}
    world.supervisor.step()
    world.supervisor.step()
    lock, = seen
    assert lock.parent == world.state / 'repos/acme/app' and lock.name.startswith(f'serve-child.{os.getpid()}.')
    # the supervisor's own copy is closed again: no descriptor of ours still points at the file
    assert str(lock) not in [os.readlink(f'/proc/self/fd/{fd}') for fd in os.listdir('/proc/self/fd')
                             if os.path.islink(f'/proc/self/fd/{fd}')]


def test_a_failed_start_leaves_no_lock_file(tmp_path):
    world = World(tmp_path, ONE)
    world.plan = {APP: [None]}
    world.until = 1
    world.supervisor.step()
    assert not lock_files(world)


def test_the_lock_layout_passes_the_migration_check_forward_and_on_rollback(tmp_path, holder, monkeypatch):
    world = World(tmp_path, ONE)
    before = {p.name for p in world.state.iterdir()} if world.state.exists() else set()
    held = holder(world).hold(APP, n=1)
    free = holder(world).hold(APP, n=2)
    free.close()
    assert len(lock_files(world)) == 2
    assert {p.name for p in world.state.iterdir()} - before <= {'repos'}
    assert not migrate.pending(world.config)   # `git diff origin/main -- baton/migrate.py` is empty
    reached = []
    monkeypatch.setattr(serve, 'main', lambda config: reached.append('serve') or 0)
    monkeypatch.setattr(tick, 'run', lambda ticks: reached.append('child') or 0)
    assert bootstrap.main(['--config', str(world.path), 'serve']) == 0
    assert bootstrap.main(['--config', str(world.path), '--repo', APP, '--serve-child']) == 0
    assert reached == ['serve', 'child']
    assert held


def test_a_supervisor_adds_nothing_but_repos_below_the_state_directory(tmp_path):
    world = World(tmp_path, ONE)
    world.until = 1
    world.plan = {APP: [(1000, 0)]}
    world.supervisor.config = world.config
    fd, path = world.supervisor.lock_child(APP)   # the first thing a start creates
    os.close(fd)
    world.supervisor.step()
    assert not migrate.pending(world.config)
    assert (world.state / 'serve.json').exists() and path.exists() is False


def spawned(monkeypatch, scopes):
    calls = []
    monkeypatch.setattr(serve.subprocess, 'Popen', lambda argv, **kwargs: calls.append((argv, kwargs)))
    if scopes:
        monkeypatch.setenv('BATON_CHILD_SCOPES', '1')
    else:
        monkeypatch.delenv('BATON_CHILD_SCOPES', raising=False)
    serve.spawn_child(Path('/etc/baton.toml'), APP, issue='12', lock_fd=9)
    return calls[0]


def test_in_scope_mode_the_child_starts_in_its_own_scope_in_the_children_slice(monkeypatch):
    argv, kwargs = spawned(monkeypatch, True)
    inner = serve.command(Path('/etc/baton.toml'), APP, issue='12')
    assert argv[:7] == ['systemd-run', '--user', '--scope', '--collect', '--quiet',
                        '--slice=baton-children.slice', '--unit']
    assert argv[7].startswith('baton-child-acme-app-') and argv[8:] == ['--', *inner]
    assert kwargs['pass_fds'] == (9,)


def test_without_scope_mode_the_child_is_a_plain_popen(monkeypatch):
    argv, kwargs = spawned(monkeypatch, False)
    assert argv == serve.command(Path('/etc/baton.toml'), APP, issue='12')
    assert kwargs['pass_fds'] == (9,)


def test_scope_mode_never_falls_back_to_popen_of_the_command(monkeypatch):
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        raise FileNotFoundError('systemd-run')
    monkeypatch.setattr(serve.subprocess, 'Popen', popen)
    monkeypatch.setenv('BATON_CHILD_SCOPES', '1')
    with pytest.raises(FileNotFoundError):
        serve.spawn_child(Path('/etc/baton.toml'), APP)
    assert len(calls) == 1 and calls[0][0] == 'systemd-run'


FAKE_SYSTEMD_RUN = """#!/bin/sh
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


@pytest.mark.parametrize('scopes', [False, True])
def test_the_launcher_reports_the_childs_exit_code(tmp_path, monkeypatch, scopes):
    # in scope mode systemd-run execs the command in place; a stand-in on PATH does the same
    fake = tmp_path / 'bin' / 'systemd-run'
    fake.parent.mkdir()
    fake.write_text(FAKE_SYSTEMD_RUN)
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', f'{fake.parent}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setattr(serve, 'command', lambda *args, **kwargs: [sys.executable, '-c', 'raise SystemExit(7)'])
    if scopes:
        monkeypatch.setenv('BATON_CHILD_SCOPES', '1')
    else:
        monkeypatch.delenv('BATON_CHILD_SCOPES', raising=False)
    assert serve.spawn_child(Path('/etc/baton.toml'), APP).wait(timeout=20) == 7


@pytest.mark.parametrize('kind', ['spawn', 'exit'])
def test_a_launch_failure_takes_the_backoff_and_the_third_alerts(tmp_path, kind):
    world = World(tmp_path, ONE)
    if kind == 'spawn':
        plain = world.spawn

        def spawn(path, name, **kwargs):
            plain(path, name, **kwargs)
            raise FileNotFoundError('systemd-run')
        world.supervisor.spawn = spawn
    else:
        world.plan = {APP: [(0, 1)] * 3}
    starts = world.run(500)
    assert [t for t, _ in starts][:3] == [0, 60, 180]   # poll, then doubled
    expected = f'{APP} could not start: FileNotFoundError' if kind == 'spawn' else f'{APP} exited 1'
    assert f'serve: {expected}' in world.log()
    alert = world.sent[0]
    assert alert[1] == 'failing'
    assert ('its tick could not start' if kind == 'spawn' else 'its tick exited 1') in alert[2]


def test_maintenance_wait_does_not_drain_while_an_outliving_child_holds_its_work_lock(host):  # noqa: F811
    lock = host.state / APP_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    code = ('import fcntl, sys, time\nf = open(sys.argv[1], "a")\nfcntl.flock(f, fcntl.LOCK_EX)\n'
            'print("held", flush=True)\ntime.sleep(60)\n')
    child = subprocess.Popen([sys.executable, '-c', code, str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'held'
        assert host.maint('on', '--wait', '--timeout', '1s', '--reason', 'deploy') == 75
    finally:
        child.kill()
        child.wait()
    assert host.maint('on', '--wait', '--timeout', '30s', '--reason', 'deploy') == 0


def test_the_unit_stops_fast_keeps_mixed_kill_mode_and_turns_scopes_on():
    unit = (ROOT / 'systemd/baton-serve.service').read_text().splitlines()
    for line in ('TimeoutStopSec=30s', 'Restart=always', 'KillMode=mixed', 'Environment=BATON_CHILD_SCOPES=1'):
        assert line in unit
