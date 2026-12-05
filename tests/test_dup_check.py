"""bin/dup-check.sh: the duplicate-code gate (jscpd with a committed baseline)."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'bin' / 'dup-check.sh'
REUSE_LINE = 'Duplicated code: reuse the existing implementation or move shared prompt text into bin/partials/ (AGENTS.md).'

if shutil.which('npx') is None and not os.environ.get('CI'):
    pytest.skip('npx is not installed', allow_module_level=True)


def _function(name):
    body = ''.join(
        f'    value_{i} = compute_something_{i}(argument, {i}) + offset_{i}\n    results.append(value_{i})\n'
        for i in range(10)
    )
    return f'def {name}(argument, offset_0, offset_1, offset_2, offset_3, offset_4, offset_5, offset_6, offset_7, offset_8, offset_9):\n    results = []\n{body}    return results\n'


def _empty_baseline(tmp_path):
    path = tmp_path / 'empty-baseline.json'
    path.write_text(json.dumps({'version': 1, 'fingerprints': {}}))
    return path


def _run(root, baseline):
    assert shutil.which('npx'), 'npx is required under CI'
    return subprocess.run(['bash', str(SCRIPT), str(root), str(baseline)], capture_output=True, text=True)


def _output(result):
    return result.stdout + result.stderr


def _tree(tmp_path):
    root = tmp_path / 'tree'
    (root / 'baton').mkdir(parents=True)
    (root / 'bin' / 'partials').mkdir(parents=True)
    return root


def test_the_repository_passes_with_the_committed_baseline():
    result = _run(ROOT, ROOT / '.jscpd-baseline.json')
    assert result.returncode == 0, _output(result)


def test_a_copied_python_function_fails_naming_both_files(tmp_path):
    root = _tree(tmp_path)
    (root / 'baton' / 'first.py').write_text(_function('collect'))
    (root / 'baton' / 'second.py').write_text(_function('collect'))
    result = _run(root, _empty_baseline(tmp_path))
    out = _output(result)
    assert result.returncode != 0, out
    assert 'first.py' in out and 'second.py' in out
    assert REUSE_LINE in out


def test_a_pasted_partial_fails_but_the_include_line_passes(tmp_path):
    root = _tree(tmp_path)
    partial = (ROOT / 'bin' / 'partials' / 'shell-denials.md').read_text()
    (root / 'bin' / 'partials' / 'shell-denials.md').write_text(partial)
    (root / 'bin' / 'included-prompt.md').write_text('# Role\n\n{{> shell-denials}}\n')
    result = _run(root, _empty_baseline(tmp_path))
    assert result.returncode == 0, _output(result)

    (root / 'bin' / 'pasted-prompt.md').write_text('# Role\n\n' + partial)
    result = _run(root, _empty_baseline(tmp_path))
    out = _output(result)
    assert result.returncode != 0, out
    assert 'pasted-prompt.md' in out and 'shell-denials.md' in out


def test_a_clone_that_only_moves_lines_stays_green(tmp_path):
    root = _tree(tmp_path)
    (root / 'baton' / 'first.py').write_text(_function('collect'))
    (root / 'baton' / 'second.py').write_text(_function('collect'))
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps({'version': 1, 'fingerprints': {}}))
    update = subprocess.run(
        ['bash', str(SCRIPT), str(root), str(baseline)],
        capture_output=True, text=True, env={**os.environ, 'JSCPD_UPDATE_BASELINE': '1'},
    )
    assert update.returncode == 0, _output(update)
    assert json.loads(baseline.read_text())['fingerprints']

    (root / 'baton' / 'second.py').write_text('\n\n\n' + _function('collect'))
    result = _run(root, baseline)
    assert result.returncode == 0, _output(result)
