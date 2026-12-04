"""Which config every entry point loads: --config, else $BATON_CONFIG, else <install dir>/config.toml (#516)."""
import importlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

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
    """The conftest replaces session.resolve in-process, so the real one runs in a child."""
    def error_of(**env):
        base = {k: v for k, v in os.environ.items() if k != 'BATON_CONFIG'}
        out = subprocess.run([sys.executable, '-c', 'from baton import session; session.resolve()'],
                             cwd=ROOT, env={**base, **env}, capture_output=True, text=True)
        return out.stderr
    assert str(tmp_path / 'env.toml') in error_of(BATON_CONFIG=str(tmp_path / 'env.toml'))
    assert str(INSTALL_DEFAULT) in error_of() or INSTALL_DEFAULT.exists()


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


def postmerge_state(monkeypatch, argv):
    seen = []
    monkeypatch.setattr(telemetry, 'postmerge', lambda state, *a, **k: seen.append(state))
    monkeypatch.setattr(sys, 'argv', ['telemetry.py', *argv])
    telemetry.main()
    return seen[0]


def test_postmerge_ledger_follows_the_runner_config(monkeypatch, tmp_path):
    c, state_c = runner_config(tmp_path, 'c')
    other, state_other = runner_config(tmp_path, 'other')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('BATON_CONFIG', raising=False)
    assert postmerge_state(monkeypatch, ['--runner-config', str(c), 'postmerge']) == state_c
    monkeypatch.setenv('BATON_CONFIG', str(c))
    assert postmerge_state(monkeypatch, ['postmerge']) == state_c
    assert postmerge_state(monkeypatch, ['--runner-config', str(other), 'postmerge']) == state_other
    explicit = tmp_path / 'explicit'
    assert postmerge_state(monkeypatch, ['--runner-config', str(c), '--state', str(explicit), 'postmerge']) == explicit
    monkeypatch.delenv('BATON_CONFIG')
    assert postmerge_state(monkeypatch, ['postmerge']) == tmp_path / 'home/.local/state/baton'
