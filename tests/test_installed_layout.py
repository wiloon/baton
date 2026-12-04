"""Assets come from the running code in the installed layout (BATON_RELEASE), not from the config (#516)."""
from pathlib import Path
import sys

import pytest

from conftest import FULL
import baton
from baton import config, hooks
from baton.initialization import child_environment

CODE_ROOT = Path(baton.__file__).resolve().parents[1]
LINE = 'self_dir = "bin"\n'


def write(tmp_path, self_dir, state=None):
    """A copy of the test config in tmp_path/etc, with self_dir replaced (None: unset)."""
    text = FULL.read_text()
    assert LINE in text
    text = text.replace(LINE, '' if self_dir is None else f'self_dir = "{self_dir}"\n')
    if state:
        text = text.replace('state = "~/.local/state/baton"', f'state = "{state}"')
    path = tmp_path / 'etc' / 'config.toml'
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize('value', [None, 'bin'])
def test_installed_self_dir_is_the_running_codes_bin(tmp_path, monkeypatch, value):
    monkeypatch.setenv('BATON_RELEASE', str(CODE_ROOT))
    c = config.load(write(tmp_path, value, state='st'), home=tmp_path)
    assert c.paths.self_dir == CODE_ROOT / 'bin'
    assert c.paths.state == tmp_path / 'etc' / 'st'


@pytest.mark.parametrize('value', ['/opt/x/bin', '~/baton/current/bin', '../x', 'current/bin'])
def test_installed_rejects_any_other_self_dir(tmp_path, monkeypatch, value):
    monkeypatch.setenv('BATON_RELEASE', str(CODE_ROOT))
    with pytest.raises(config.ConfigError, match='self_dir') as err:
        config.load(write(tmp_path, value), home=tmp_path)
    assert value in str(err.value)


def test_checkout_layout_keeps_self_dir_configurable(tmp_path, monkeypatch):
    monkeypatch.delenv('BATON_RELEASE', raising=False)
    assert config.load(write(tmp_path, '/opt/x/bin'), home=tmp_path).paths.self_dir == Path('/opt/x/bin')
    assert config.load(write(tmp_path, 'bin'), home=tmp_path).paths.self_dir == tmp_path / 'etc' / 'bin'


def test_telemetry_switch_in_state_or_self_dir(tmp_path):
    state, own = tmp_path / 'state', tmp_path / 'bin'
    state.mkdir()
    own.mkdir()
    assert not hooks.Telemetry(own, state, 'o/r').enabled
    (own / 'telemetry-enabled').touch()
    assert hooks.Telemetry(own, state, 'o/r').enabled
    (own / 'telemetry-enabled').unlink()
    (state / 'telemetry-enabled').touch()
    assert hooks.Telemetry(own, state, 'o/r').enabled


def test_tool_path_drops_the_running_interpreters_venv(tmp_path):
    c = config.load(write(tmp_path, 'bin'), home=tmp_path)
    own = str(Path(sys.prefix) / 'bin')
    tools = child_environment(c, {'PATH': f'{own}:/usr/bin'})['PATH'].split(':')
    assert own not in tools and '/usr/bin' in tools
