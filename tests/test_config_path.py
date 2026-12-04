"""Which config every entry point loads: --config, else $BATON_CONFIG, else <install dir>/config.toml (#516)."""
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from conftest import FULL
from baton import audit, config

ROOT = Path(__file__).resolve().parents[1]
INSTALL_DEFAULT = ROOT / 'config.toml'


class Loaded(Exception):
    def __init__(self, path):
        self.path = Path(path)


def stop(path, *args, **kwargs):
    raise Loaded(path)


# (module, loader name in it, argv that gets past argparse)
ENTRY_POINTS = [
    ('baton.bootstrap', 'load', []),
    ('baton.config', 'load', []),
    ('baton.maintenance', 'load', ['status']),
    ('baton.migrate', 'load', ['acme/app']),
    ('baton.nightly', 'load', []),
    ('baton.quota_worker', 'load', []),
    ('baton.retrospectives', 'load', ['catch-up']),
    ('baton.tmp_sweep', 'load', []),
]


def loaded_by(module, loader, argv, monkeypatch):
    mod = importlib.import_module(module)
    if module == 'baton.nightly':
        monkeypatch.setattr(config, 'load', stop)
    else:
        monkeypatch.setattr(mod, loader, stop)
    with pytest.raises(Loaded) as seen:
        mod.main(argv)
    return seen.value.path


@pytest.mark.parametrize('module,loader,rest', ENTRY_POINTS)
def test_flag_beats_environment_beats_install_dir(module, loader, rest, monkeypatch, tmp_path):
    monkeypatch.setenv('BATON_CONFIG', str(tmp_path / 'env.toml'))
    flagged = tmp_path / 'flag.toml'
    assert loaded_by(module, loader, ['--config', str(flagged), *rest], monkeypatch) == flagged
    assert loaded_by(module, loader, rest, monkeypatch) == tmp_path / 'env.toml'
    monkeypatch.delenv('BATON_CONFIG')
    assert loaded_by(module, loader, rest, monkeypatch) == INSTALL_DEFAULT
    monkeypatch.setenv('BATON_CONFIG', '')
    assert loaded_by(module, loader, rest, monkeypatch) == INSTALL_DEFAULT


def test_audit_without_a_flag(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, 'load', stop)
    monkeypatch.setenv('BATON_CONFIG', str(tmp_path / 'env.toml'))
    with pytest.raises(Loaded) as seen:
        audit.main(['probes'])
    assert seen.value.path == tmp_path / 'env.toml'
    monkeypatch.delenv('BATON_CONFIG')
    with pytest.raises(Loaded) as seen:
        audit.main(['probes'])
    assert seen.value.path == INSTALL_DEFAULT


def test_session_resolve_fallback(tmp_path):
    """The conftest replaces session.resolve in-process, so the real one runs in a child
    whose loader reports the path it was given."""
    code = ('from baton import session\n'
            'def load(path):\n'
            '    print("LOADED", path)\n'
            '    raise SystemExit(0)\n'
            'session.load = load\n'
            'session.resolve()\n')

    def loaded_path(**env):
        base = {k: v for k, v in os.environ.items() if k != 'BATON_CONFIG'}
        out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env={**base, **env},
                             capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        return out.stdout.split('LOADED ', 1)[1].strip()
    assert loaded_path(BATON_CONFIG=str(tmp_path / 'env.toml')) == str(tmp_path / 'env.toml')
    assert loaded_path() == str(INSTALL_DEFAULT)


# --- bin/telemetry.py postmerge ledger ---

SPEC = importlib.util.spec_from_file_location('telemetry_for_config_path', ROOT / 'bin/telemetry.py')
telemetry = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(telemetry)


def runner_config(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir()
    text = FULL.read_text().replace('state = "~/.local/state/baton"', f'state = "{name}-state"', 1)
    assert f'{name}-state' in text
    (directory / 'config.toml').write_text(text)
    return directory / 'config.toml', directory / f'{name}-state'


def seed_merged(state, name):
    tasks = state / 'telemetry/tasks'
    tasks.mkdir(parents=True)
    (tasks / f'{name}.json').write_text(json.dumps(
        dict(pipeline_id=name, task_status='merged', pr=7, repo='acme/app', ended=time.time() - 60)))
    return state / 'telemetry/postmerge' / f'{name}.json'


def run_postmerge(monkeypatch, argv, written):
    monkeypatch.setattr(telemetry, 'gh_timeline', lambda repo, pr: [])
    monkeypatch.setattr(telemetry.time, 'sleep', lambda s: None)
    monkeypatch.setattr(sys, 'argv', ['telemetry.py', *argv])
    telemetry.main()
    assert written.is_file()


def test_postmerge_ledger_follows_the_runner_config(monkeypatch, tmp_path):
    c, state_c = runner_config(tmp_path, 'c')
    other, state_other = runner_config(tmp_path, 'other')
    home_state = tmp_path / 'home/.local/state/baton'
    explicit = tmp_path / 'explicit'
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('BATON_CONFIG', raising=False)
    cases = [
        (['--runner-config', str(c), 'postmerge'], None, state_c),
        (['postmerge'], c, state_c),
        (['--runner-config', str(other), 'postmerge'], c, state_other),
        (['--runner-config', str(c), '--state', str(explicit), 'postmerge'], None, explicit),
        (['postmerge'], None, home_state),
    ]
    for argv, env, state in cases:
        if env is None:
            monkeypatch.delenv('BATON_CONFIG', raising=False)
        else:
            monkeypatch.setenv('BATON_CONFIG', str(env))
        run_postmerge(monkeypatch, argv, seed_merged(state, 'p'))
        (state / 'telemetry/postmerge/p.json').unlink()
        (state / 'telemetry/tasks/p.json').unlink()
        (state / 'telemetry/tasks').rmdir()
        (state / 'telemetry/postmerge').rmdir()


def test_other_commands_ignore_baton_config(monkeypatch, tmp_path, capsys):
    home = tmp_path / 'home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('BATON_CONFIG', str(tmp_path / 'missing-and-invalid.toml'))
    monkeypatch.setattr(sys, 'argv', ['telemetry.py', 'must-fix'])
    monkeypatch.setattr(sys, 'stdin', io.StringIO('## Must fix\n\n1. x\n'))
    telemetry.main()
    assert capsys.readouterr().out.strip().isdigit()
    c, state_c = runner_config(tmp_path, 'c')
    monkeypatch.setenv('BATON_CONFIG', str(c))
    monkeypatch.setattr(sys, 'argv', ['telemetry.py', 'attempt', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002', '1', '0'])
    with pytest.raises(FileNotFoundError) as missing:
        telemetry.main()
    assert Path(missing.value.filename).is_relative_to(home / '.local/state/baton')
    assert not state_c.exists()
