"""Runner start and a renamed vendor (#794), through bootstrap.main."""
import json

import pytest
from baton import agents, bootstrap, runner_log, tick
from baton.config import load, repo_dirs
from test_bootstrap import walked  # noqa: F401  (fixture)

OLD_GLOBAL = ('quota-cursor.json', 'credential-cursor.json', 'quota-probes/cursor.json', 'cursor-cooldown-until',
              'vendor-leases/cursor', 'quota-probes/cursor.lock', 'quota-locks/cursor')
WRITTEN_BY_RUN = {'digest-last'}
KEPT = ('cursor-runs-2026-10-24',)


@pytest.fixture
def renamed(walked, monkeypatch):  # noqa: F811
    """A registry whose id is grok (cursor -> grok) and a state holding the old and new files."""
    original = dict(agents.ADAPTERS)

    def load_then_rename(path):
        """The configuration still names cursor; the registry loses it once the file is read."""
        monkeypatch.setattr(agents, 'ADAPTERS', original)
        loaded = load(path)
        adapters = {k: v for k, v in original.items() if k != 'cursor'}
        adapters['grok'] = original['cursor']
        monkeypatch.setattr(agents, 'ADAPTERS', adapters)
        monkeypatch.setattr(agents, 'VENDOR_ALIASES', {'cursor': 'grok'})
        return loaded
    monkeypatch.setattr(bootstrap, 'load', load_then_rename)
    monkeypatch.setattr(tick, 'run', lambda ticks: 0)
    config = load(walked.source)
    walked.config = config
    walked.state = config.paths.state
    walked.repo_state = repo_dirs(config.paths, config.repos[0]).state
    walked.repo_state.mkdir(parents=True)
    for name in (*OLD_GLOBAL, *KEPT, *(n.replace('cursor', 'grok') for n in OLD_GLOBAL)):
        path = walked.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('x')
    walked.files = lambda: sorted(p.relative_to(walked.state).as_posix() for p in walked.state.rglob('*')
                                 if p.is_file() and p.name not in WRITTEN_BY_RUN and 'logs' not in p.parts)
    walked.log = lambda: ''.join(line for line in runner_log.lines(config.paths.logs) if 'renamed' in line)
    walked.command = ('--repo', 'acme/app', 'pr', '1')
    return walked


def test_drop_removes_old_files_once_and_keeps_runs_and_new_files(renamed):
    assert renamed.run(*renamed.command) == 0
    assert renamed.files() == sorted([*KEPT, *(n.replace('cursor', 'grok') for n in OLD_GLOBAL)])
    assert renamed.log().count('removed') == 1
    assert renamed.run(*renamed.command) == 0
    assert renamed.log().count('removed') == 1


def refusing(renamed, name, text):
    path = renamed.repo_state / name
    path.write_text(text)
    return path


@pytest.mark.parametrize('name, record', [
    ('cursor-fix-base-7', 'abc'),
    ('handoff-retry-7-x.json', json.dumps({'continuation': {'reviewer': 'cursor'}})),
    ('handoff-waiting-7-x.json', json.dumps({'continuation': {'fixer': 'cursor'}})),
    ('dev-attempts-3.json', json.dumps([['cursor', 'm', 1, 2]])),
    ('pr-opening-3.json', json.dumps({'vendor': 'cursor'})),
    ('pr-opening-4.json', json.dumps({'attempts': [['cursor', 'm', 1, 2]]})),
])
def test_saved_work_naming_the_old_vendor_refuses_and_deletes_nothing(renamed, capsys, name, record):
    refusing(renamed, name, record)
    before = renamed.files()
    assert renamed.run(*renamed.command) == 2
    assert name in capsys.readouterr().err
    assert renamed.files() == before
    assert not renamed.log()


def test_a_damaged_record_alone_does_not_refuse(renamed):
    refusing(renamed, 'handoff-retry-7-x.json', '{broken')
    assert renamed.run(*renamed.command) == 0


def test_a_serve_child_neither_drops_nor_logs(renamed):
    before = renamed.files()
    assert renamed.run('--repo', 'acme/app', '--serve-child') == 0
    assert renamed.files() == before
    assert not renamed.log()


def test_the_production_registry_neither_refuses_nor_drops(renamed, monkeypatch):
    monkeypatch.setattr(bootstrap, 'load', load)
    refusing(renamed, 'cursor-fix-base-7', 'abc')
    before = renamed.files()
    assert renamed.run(*renamed.command) == 0
    assert renamed.files() == before
    assert not renamed.log()
