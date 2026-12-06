"""bin/dup-check.sh: the duplicate-code gate (jscpd against the merge-base with origin/main)."""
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


def _function(name, prefix='compute_something'):
    body = ''.join(
        f'    value_{i} = {prefix}_{i}(argument, {i}) + offset_{i}\n    results.append(value_{i})\n'
        for i in range(10)
    )
    return f'def {name}(argument, offset_0, offset_1, offset_2, offset_3, offset_4, offset_5, offset_6, offset_7, offset_8, offset_9):\n    results = []\n{body}    return results\n'


def _lines(count, prefix='step'):
    """`count` lines of ordinary Python, together well over 50 tokens."""
    return ''.join(f'    {prefix}_{i} = handle_{prefix}_{i}(first_argument, second_argument, {i}) + offset_{i}\n' for i in range(count))


def _git(repo, *args, check=True):
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=check, env=env)


def _write(repo, files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _commit(repo, files, message='change'):
    _write(repo, files)
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', message)


def _repo(tmp_path, files=None):
    """A git repository whose origin/main is the commit holding `files`."""
    repo = tmp_path / 'repo'
    (repo / 'baton').mkdir(parents=True)
    (repo / 'bin' / 'partials').mkdir(parents=True)
    _git(repo, 'init', '-q', '-b', 'main')
    _commit(repo, {'baton/__init__.py': '', **(files or {})}, 'base')
    _git(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    _git(repo, 'checkout', '-q', '-b', 'topic')
    return repo


def _run(repo, **env):
    assert shutil.which('npx'), 'npx is required under CI'
    full_env = {k: v for k, v in os.environ.items() if k != 'GITHUB_BASE_REF'}
    return subprocess.run(['bash', str(SCRIPT), str(repo)], capture_output=True, text=True, env={**full_env, **env})


def _output(result):
    return result.stdout + result.stderr


def _passes(result):
    assert result.returncode == 0, _output(result)


def _fails_naming(result, *names):
    out = _output(result)
    assert result.returncode != 0, out
    for name in names:
        assert name in out
    assert REUSE_LINE in out


def test_the_repository_passes_without_a_baseline_file():
    assert not (ROOT / '.jscpd-baseline.json').exists()
    _passes(_run(ROOT))


def test_a_committed_copy_of_a_six_line_block_fails_naming_both_files(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': 'def first():\n' + _lines(6)})
    _commit(repo, {'baton/second.py': 'def second():\n' + _lines(6)})
    _fails_naming(_run(repo), 'first.py', 'second.py')


def test_a_committed_four_line_repeat_passes(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': 'def first():\n' + _lines(4)})
    _commit(repo, {'baton/second.py': 'def second():\n' + _lines(4)})
    _passes(_run(repo))


def _clone_pair(tmp_path):
    return _repo(tmp_path, {'baton/first.py': _function('collect'), 'baton/second.py': _function('collect')})


def test_a_line_shift_of_an_existing_clone_passes(tmp_path):
    repo = _clone_pair(tmp_path)
    _commit(repo, {'baton/second.py': '\n\n\n' + _function('collect')})
    _passes(_run(repo))


def test_changing_tokens_in_only_one_file_of_an_existing_clone_passes(tmp_path):
    repo = _clone_pair(tmp_path)
    _commit(repo, {'baton/second.py': _function('collect', prefix='compute_other')})
    _passes(_run(repo))


def test_changing_the_shared_tokens_in_both_files_is_a_new_clone(tmp_path):
    repo = _clone_pair(tmp_path)
    _commit(repo, {'baton/first.py': _function('collect', prefix='compute_other'), 'baton/second.py': _function('collect', prefix='compute_other')})
    _fails_naming(_run(repo), 'first.py', 'second.py')


def test_a_third_copy_of_an_existing_clone_fails(tmp_path):
    repo = _clone_pair(tmp_path)
    _commit(repo, {'baton/third.py': _function('collect')})
    _fails_naming(_run(repo), 'third.py')


def test_a_failing_run_ends_with_the_new_clones_locations(tmp_path):
    repo = _clone_pair(tmp_path)
    _commit(repo, {'baton/third.py': _function('collect')})
    result = _run(repo)
    assert result.returncode != 0
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert lines[-3:] == ['New clones:', '- first.py [1:1 - 23:19] (23 lines, 192 tokens)', 'third.py [1:1 - 23:19]'], result.stdout
    assert 'second.py' not in ' '.join(lines[-3:])


def test_a_duplicate_only_in_the_working_tree_is_not_scanned(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': _function('collect')})
    _commit(repo, {'baton/other.py': 'VALUE = 1\n'})
    _write(repo, {'baton/second.py': _function('collect')})
    _passes(_run(repo))


def test_the_scan_worktree_is_removed_afterwards(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': _function('collect')})
    _commit(repo, {'baton/second.py': _function('collect')})
    _run(repo)
    assert _git(repo, 'worktree', 'list', '--porcelain').stdout.count('worktree ') == 1


PARTIAL = ''.join((ROOT / 'bin' / 'partials' / 'shell-denials.md').read_text().splitlines(keepends=True)[:5])   # its five lines at the time of the test


def test_an_include_line_passes(tmp_path):
    repo = _repo(tmp_path, {'bin/partials/shell-denials.md': PARTIAL})
    _commit(repo, {'bin/included-prompt.md': '# Role\n\n{{> shell-denials}}\n'})
    _passes(_run(repo))


def test_a_pasted_five_line_partial_passes(tmp_path):
    repo = _repo(tmp_path, {'bin/partials/shell-denials.md': PARTIAL})
    _commit(repo, {'bin/pasted-prompt.md': '# Role\n\n' + PARTIAL})
    _passes(_run(repo))


def test_a_pasted_partial_block_of_six_lines_fails(tmp_path):
    partial = PARTIAL + 'Report outcomes faithfully: say what failed, with the output, and what was skipped.\n'
    repo = _repo(tmp_path, {'bin/partials/shell-denials.md': partial})
    _commit(repo, {'bin/pasted-prompt.md': '# Role\n\n' + partial})
    _fails_naming(_run(repo), 'pasted-prompt.md', 'shell-denials.md')


def test_a_duplicate_under_tests_fixtures_passes(tmp_path):
    repo = _repo(tmp_path, {'tests/fixtures/one.py': _function('collect')})
    _commit(repo, {'tests/fixtures/two.py': _function('collect')})
    _passes(_run(repo))


def test_a_missing_base_ref_fails_naming_it(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, 'update-ref', '-d', 'refs/remotes/origin/main')
    result = _run(repo)
    assert result.returncode != 0
    assert 'origin/main' in _output(result)


def test_a_base_without_a_merge_base_fails(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, 'checkout', '-q', '--orphan', 'unrelated')
    _commit(repo, {'baton/other.py': 'VALUE = 1\n'}, 'unrelated root')
    result = _run(repo)
    assert result.returncode != 0
    assert 'origin/main' in _output(result)


def test_a_merge_base_equal_to_head_passes_without_scanning(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': _function('collect'), 'baton/second.py': _function('collect')})
    _passes(_run(repo))


def test_github_base_ref_selects_the_base(tmp_path):
    repo = _repo(tmp_path, {'baton/first.py': _function('collect')})
    _git(repo, 'update-ref', 'refs/remotes/origin/release', 'HEAD')
    _commit(repo, {'baton/second.py': _function('collect')})
    _git(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    _fails_naming(_run(repo, GITHUB_BASE_REF='release'), 'first.py', 'second.py')
    _passes(_run(repo))
    _passes(_run(repo, GITHUB_BASE_REF='absent'))


def test_ci_checks_out_full_history_and_runs_the_same_command_as_local():
    ci = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
    test_job = ci.split('\n  gitleaks:')[0]
    assert 'fetch-depth: 0' in test_job
    assert 'persist-credentials: false' in test_job
    assert 'run: bash bin/dup-check.sh' in test_job
    assert '\nbash bin/dup-check.sh\n' in (ROOT / 'CONTRIBUTING.md').read_text()
