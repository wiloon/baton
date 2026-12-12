"""baton.vendor_state: the runner-wide per-vendor paths match what production writes and what rename and migration touch (#868)."""
from dataclasses import replace
import time

import pytest

from baton import capacity, migrate, quota, quota_worker, session, vendor_policy, vendor_rename, vendor_state
from test_settle import probe_cli  # noqa: F401  (fixture)

SHARED = 'quota-locks/shared-state'


def relative_files(state):
    """Every runner-wide file under STATE, as relative posix names; logs and ctx are not state."""
    skipped = {'logs', 'ctx'}
    return {path.relative_to(state).as_posix() for path in state.rglob('*')
            if path.is_file() and not skipped & set(path.relative_to(state).parts)}


def expected(state, vendor):
    return {path.relative_to(state).as_posix()
            for path in (*vendor_state.files(state, vendor), vendor_state.lock(state, vendor))}


def write_through_production(config, vendor):
    """Create the vendor's files with the code that writes them in production."""
    state, now = config.paths.state, time.time()
    # The probe finds no quota in the stubbed CLI's output, so its backoff record survives.
    assert quota_worker.run(config)[0]['state'] == 'probe_incomplete'
    quota.record(state, vendor, {n: dict(used=.2, resets_at=now + 10000) for n in ('five_hour', 'seven_day')}, now)
    quota.credential(state, vendor, 'authenticated', now)
    vendor_policy.rest(state, vendor, int(now) + 600)
    with capacity.running(state, vendor):
        pass
    with quota.locked(state, vendor):
        pass


@pytest.fixture
def populated(probe_cli, tmp_path):  # noqa: F811
    env = session.resolve()
    config = replace(env.config, quota=replace(env.config.quota, vendor_pool=('codex',), vendor_extra=()))
    config.paths.state.mkdir(parents=True, exist_ok=True)
    write_through_production(config, 'codex')
    return config, config.paths.state, 'codex'


def test_the_production_writers_create_exactly_the_files_vendor_state_lists(populated):
    _, state, vendor = populated
    created = relative_files(state)
    assert SHARED in created   # the shared lock vendor_policy.rest takes
    created -= {SHARED}
    created = {name for name in created if '-runs-' not in name}
    assert created == expected(state, vendor)


def test_drop_removes_exactly_the_listed_files_and_leaves_the_rest(populated, monkeypatch):
    config, state, vendor = populated
    (state / 'codex-runs-2026-10-24').write_text('3\n')
    other = state / 'quota-other.json'
    other.write_text('{}')
    monkeypatch.setattr(vendor_rename, 'pairs', lambda: [('codex', 'newcodex')])
    before = relative_files(state)
    vendor_rename.drop(config)
    assert before - relative_files(state) == expected(state, vendor)
    assert relative_files(state) - before == set()
    assert (state / 'codex-runs-2026-10-24').exists() and other.exists() and (state / SHARED).exists()


def test_migration_neither_blocks_on_nor_moves_the_vendor_files(populated):
    config, state, vendor = populated
    state = config.paths.state
    for path in (*vendor_state.files(state, vendor), vendor_state.lock(state, vendor)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert migrate.pending(config) == ''
    migrate.migrate(config, config.repos[0].gh_repo, None, log=lambda _: None)
    assert all(path.exists() for path in (*vendor_state.files(state, vendor), vendor_state.lock(state, vendor)))
