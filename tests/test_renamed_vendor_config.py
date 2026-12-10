"""--validate and a configuration that still names a renamed vendor (#797, ADR 0040)."""
from pathlib import Path

import pytest

from baton import agents, bootstrap

EXAMPLE = (Path(__file__).resolve().parent.parent / 'config.example.toml').read_text()

# (old text, new text): every place the example names the vendor id cursor.
PIECES = {
    'table': ('[vendors.cursor]\nadapter = "cursor"', '[vendors.grok]\nadapter = "grok"'),
    'route': ('cursor = { model = ', 'grok = { model = '),
    'retrospective': ('model_cursor = ', 'model_grok = '),
    'preference': ('dev = ["cursor", ', 'dev = ["grok", '),
}


def example_renamed(*kept):
    """The example with every piece renamed to grok except the named ones."""
    text = EXAMPLE
    for name, (old, new) in PIECES.items():
        if name not in kept:
            assert old in text
            text = text.replace(old, new)
    return text


def validate(tmp_path, capsys, text):
    path = tmp_path / 'config.toml'
    path.write_text(text)
    code = bootstrap.main(['--config', str(path), '--validate'])
    return code, capsys.readouterr()


@pytest.fixture
def renamed(monkeypatch):
    adapters = {k: v for k, v in agents.ADAPTERS.items() if k != 'cursor'}
    adapters['grok'] = agents.ADAPTERS['cursor']
    monkeypatch.setattr(agents, 'ADAPTERS', adapters)
    monkeypatch.setattr(agents, 'VENDOR_ALIASES', {'cursor': 'grok'})


@pytest.mark.parametrize('kept', PIECES)
def test_a_config_naming_the_old_vendor_is_refused_with_both_keys(renamed, tmp_path, capsys, kept):
    code, out = validate(tmp_path, capsys, example_renamed(kept))
    assert code == 2
    assert out.err.startswith('Invalid configuration: ')
    assert 'cursor' in out.err and 'grok' in out.err and 'was renamed' in out.err


def test_the_adapter_value_of_a_renamed_table_is_refused(renamed, tmp_path, capsys):
    text = example_renamed().replace('[vendors.grok]\nadapter = "grok"', '[vendors.grok]\nadapter = "cursor"')
    code, out = validate(tmp_path, capsys, text)
    assert code == 2
    assert 'vendors.grok.adapter: vendor cursor was renamed to grok; use adapter = "grok"' in out.err


def test_the_message_names_the_location_and_the_key_to_use(renamed, tmp_path, capsys):
    code, out = validate(tmp_path, capsys, example_renamed('table'))
    assert code == 2
    assert out.err == 'Invalid configuration: vendors.cursor: vendor cursor was renamed to grok; use [vendors.grok]\n'


def test_a_fully_renamed_config_passes_the_check(renamed, tmp_path, capsys):
    code, out = validate(tmp_path, capsys, example_renamed())
    assert 'was renamed' not in out.err


def test_the_production_registry_accepts_the_example_with_cursor(tmp_path, capsys):
    code, out = validate(tmp_path, capsys, EXAMPLE)
    assert (code, out.out) == (0, 'Configuration valid\n')
