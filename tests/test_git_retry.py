"""baton.git_retry: a clone-level Git step is retried on Git's lock-file contention (#508)."""
import ast
import functools
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from baton import dev, git_retry, intake, merge, notify, session, vendors
from baton.common import git
from conftest import make_worktree, sh

LOCK_ERROR = "fatal: Unable to create '/r/.git/refs/remotes/origin/main.lock': File exists.\n"


def lock_failure(argv, text=True):
    err = LOCK_ERROR if text else LOCK_ERROR.encode()
    return subprocess.CompletedProcess(argv, 128, "" if text else b"", err)


@pytest.fixture
def repo(tmp_path):
    made = make_worktree(tmp_path)
    sh(made.repo, "git", "-C", str(made.repo), "worktree", "remove", "--force", str(made.wt))
    return made


def push_new_commit(made, tmp_path):
    other = tmp_path / "other"
    sh(tmp_path, "git", "clone", "-q", str(made.origin), str(other))
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "new")
    sh(other, "git", "push", "-q", "origin", "main")
    return sh(other, "git", "rev-parse", "HEAD")


def lock_file(made, name="refs/remotes/origin/main"):
    path = made.repo / ".git" / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


class Time:
    """A clock and a sleep that advance together."""
    def __init__(self, monkeypatch, start=1000.0):
        self.now, self.slept = start, []
        monkeypatch.setattr(git_retry, "clock", lambda: self.now)
        monkeypatch.setattr(git_retry, "sleep", self.sleep)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


# --- the classifier --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("stderr,held", [
    (LOCK_ERROR, True),
    ("error: cannot lock ref 'refs/x': Unable to create '/r/refs/x.lock': File exists.\n", True),
    (LOCK_ERROR.encode(), True),
    ("error: cannot lock ref 'refs/remotes/origin/a/b': 'refs/remotes/origin/a' exists; cannot create it\n", False),
    ("error: cannot lock ref 'refs/heads/x': is at 1 but expected 2\n", False),
    ("fatal: 'nowhere' does not appear to be a git repository\n", False),
    ("", False), (None, False)])
def test_only_a_lock_file_collision_is_a_lock_failure(stderr, held):
    assert git_retry.lock_held(stderr) is held


# --- against real Git ------------------------------------------------------------------------------------------
def test_a_held_lock_is_retried_until_it_is_released(repo, tmp_path, monkeypatch):
    new = push_new_commit(repo, tmp_path)
    lock = lock_file(repo)
    monkeypatch.setattr(git_retry, "sleep", lambda s: lock.unlink())
    lines = []
    done = git_retry.run(["git", "-C", str(repo.repo), "fetch", "-q", "origin"], capture_output=True, text=True, log=lines.append)
    assert done.returncode == 0 and sh(repo.repo, "git", "rev-parse", "origin/main") == new
    assert lines == ["git fetch: lock held, retry 2/3"]


def test_a_lock_held_to_the_end_fails_with_gits_error(repo, tmp_path, monkeypatch):
    push_new_commit(repo, tmp_path)
    lock_file(repo)
    clock = Time(monkeypatch)
    lines = []
    done = git_retry.run(["git", "-C", str(repo.repo), "fetch", "-q", "origin"], capture_output=True, text=True, log=lines.append)
    assert done.returncode != 0 and "File exists" in done.stderr
    assert clock.slept == [1, 2] and lines == ["git fetch: lock held, retry 2/3", "git fetch: lock held, retry 3/3"]


def test_an_unknown_remote_and_a_bare_ref_lock_error_get_one_attempt(repo, monkeypatch):
    clock = Time(monkeypatch)
    lines = []
    done = git_retry.run(["git", "-C", str(repo.repo), "fetch", "-q", "nowhere"], capture_output=True, text=True, log=lines.append)
    assert done.returncode != 0 and not clock.slept and not lines
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "error: cannot lock ref 'refs/heads/x': is at 1 but expected 2\n")
    git_retry.run(["git", "-C", "/r", "fetch"], runner=runner, capture_output=True, text=True, log=lines.append)
    assert len(calls) == 1 and not lines


def test_common_git_and_vendors_git_retry_the_same_way(repo, tmp_path, monkeypatch):
    new = push_new_commit(repo, tmp_path)
    lock = lock_file(repo)
    monkeypatch.setattr(git_retry, "sleep", lambda s: lock.unlink())
    assert git(repo.repo, "fetch", "-q", "origin", "main") == ""
    assert sh(repo.repo, "git", "rev-parse", "origin/main") == new
    sh(tmp_path / "other", "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "n2")
    sh(tmp_path / "other", "git", "push", "-q", "origin", "main")
    lock = lock_file(repo)
    assert vendors._git(str(repo.repo), "fetch", "-q", "origin").returncode == 0
    assert not lock.exists()


def test_a_worktree_removal_retries_and_removes_the_worktree_and_branch(repo, monkeypatch):
    wt = repo.repo.parent / "wt"
    sh(repo.repo, "git", "worktree", "add", "-q", "-b", "agent/x", str(wt), "origin/main")
    real, calls = session.run_process, []

    def run(argv, **kw):
        if argv[3:5] == ["worktree", "remove"]:
            calls.append(argv)
            if len(calls) == 1:
                return lock_failure(argv)
        return real(argv, **kw)
    monkeypatch.setattr(session, "run_process", run)
    lines = []
    monkeypatch.setattr(notify, "log", lines.append)
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    assert merge.remove_worktree(str(repo.repo), wt) is True
    assert len(calls) == 2 and not wt.exists() and lines == ["git worktree remove: lock held, retry 2/3"]
    assert sh(repo.repo, "git", "branch", "--list", "agent/x") == ""


def test_setup_worktree_retries_a_held_branch_lock(repo, monkeypatch):
    lock = lock_file(repo, "refs/heads/agent/issue-1")
    monkeypatch.setattr(git_retry, "sleep", lambda s: lock.unlink())
    lines = []
    tick = SimpleNamespace(repo_dir=str(repo.repo), log=lines.append, env=SimpleNamespace(repo=SimpleNamespace(env_files="")))
    wt = repo.repo.parent / "wt"
    assert dev.setup_worktree(tick, wt, "agent/issue-1", 1) == ("", True)
    assert sh(wt, "git", "branch", "--show-current") == "agent/issue-1"
    assert lines == ["git worktree add: lock held, retry 2/3"]


# --- output ----------------------------------------------------------------------------------------------------
def test_bytes_stay_bytes(monkeypatch):
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    done = git_retry.run(["git", "-C", "/r", "fetch"], runner=lambda argv, **kw: lock_failure(argv, text=False),
                         capture_output=True, log=lambda m: None)
    assert isinstance(done.stderr, bytes) and b"File exists" in done.stderr


def test_an_uncaptured_stderr_goes_to_the_runners_stderr(monkeypatch, capsys):
    seen = []

    def runner(argv, **kw):
        seen.append(kw)
        return lock_failure(argv)
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    done = git_retry.run(["git", "-C", "/r", "fetch"], runner=runner, log=lambda m: None)
    assert done.stderr is None and capsys.readouterr().err == LOCK_ERROR * 3
    assert all(kw["stderr"] == subprocess.PIPE for kw in seen)


# --- replay safety ---------------------------------------------------------------------------------------------
def add_attempts(tmp_path, *args, create=None):
    calls = []

    def runner(argv, **kw):
        if "show-ref" in argv:
            return subprocess.run(argv, capture_output=True)
        calls.append(argv)
        if create:
            create()
        return lock_failure(argv)
    git_retry.run(["git", "-C", str(tmp_path / "repo"), "worktree", "add", "-q", *args], runner=runner, log=lambda m: None)
    return calls


def test_a_worktree_add_is_replayed_only_while_its_target_is_free(tmp_path, monkeypatch):
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    target = tmp_path / "wt"
    assert len(add_attempts(tmp_path, str(target), "HEAD")) == 3
    assert len(add_attempts(tmp_path, str(target), "HEAD", create=target.mkdir)) == 1


def test_a_worktree_add_b_is_replayed_only_while_its_branch_is_free(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    sh(repo.repo, "git", "branch", "taken")
    calls = add_attempts(repo.repo.parent, "-b", "taken", str(tmp_path / "w1"), "main")
    assert len(calls) == 1
    calls = add_attempts(repo.repo.parent, "-b", "free", str(tmp_path / "w2"), "main")
    assert len(calls) == 3
    assert len(add_attempts(repo.repo.parent, "-B", "taken", str(tmp_path / "w3"), "main")) == 3


# --- deadlines -------------------------------------------------------------------------------------------------
def test_a_deadline_with_less_than_a_second_left_starts_no_sleep_and_no_second_attempt(monkeypatch):
    clock = Time(monkeypatch)
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        clock.now += 0.4
        return lock_failure(argv)
    clone = SimpleNamespace(env=SimpleNamespace(dirs=SimpleNamespace(clone="/r")), pr=7)
    clone.bounded = functools.partial(merge.Merger.bounded, clone)
    monkeypatch.setattr(session, "run_process", runner)
    monkeypatch.setattr(merge.time, "time", lambda: clock.now)
    assert merge.Merger.verify_updated_head(clone, "a", "b", "main", clock.now + 1.2) is False
    assert len(calls) == 1 and not clock.slept
    assert calls[0][:3] == ["timeout", "-s", "KILL"]


def test_a_deadline_with_time_left_retries_under_a_shrinking_kill_timeout(monkeypatch):
    clock = Time(monkeypatch)
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        return lock_failure(argv) if len(calls) < 3 else subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(session, "run_process", runner)
    monkeypatch.setattr(merge.time, "time", lambda: clock.now)
    done = merge.Merger.bounded(None, clock.now + 10, ["git", "-C", "/r", "fetch", "-q", "origin"])
    assert done.returncode == 0 and clock.slept == [1, 2]
    assert [c[3] for c in calls] == ["10.0", "9.0", "7.0"] and all(c[:3] == ["timeout", "-s", "KILL"] for c in calls)


def test_a_call_with_no_time_left_runs_nothing(monkeypatch):
    clock = Time(monkeypatch)
    monkeypatch.setattr(session, "run_process", lambda *a, **k: pytest.fail("ran"))
    assert merge.Merger.bounded(None, clock.now - 1, ["git", "fetch"]) is None


def test_the_intake_fetch_takes_its_timeout_in_total(monkeypatch):
    clock = Time(monkeypatch)
    start, calls = clock.now, []

    def runner(argv, **kw):
        calls.append((clock.now - start, kw["timeout"]))
        clock.now += 50
        return lock_failure(argv)
    monkeypatch.setattr(session, "run_process", runner)
    monkeypatch.setattr(notify, "log", lambda m: None)
    assert intake.git_read("/r", "fetch", "-q", "origin", timeout=120) is None
    assert calls == [(0, 120), (51, 69), (103, 17)]
    assert all(began + left <= 120 for began, left in calls)


# --- every tick-path fetch and worktree change goes through the helper ----------------------------------------------
SUBPROCESS_CALLS = {"run", "run_process", "Popen", "call", "check_call", "check_output"}


def test_no_fetch_or_worktree_change_bypasses_the_helper():
    root = Path(__file__).resolve().parents[1] / "baton"
    bypasses = []
    for path in sorted(root.glob("*.py")):
        if path.name in ("nightly.py", "migrate.py", "git_retry.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SUBPROCESS_CALLS
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in ("subprocess", "session")
                    and node.args and isinstance(node.args[0], ast.List)):
                continue
            words = [e.value for e in node.args[0].elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            if "git" not in words[:6]:
                continue
            pairs = list(zip(words, words[1:]))
            if "fetch" in words or any(a == "worktree" and b in ("add", "remove", "prune") for a, b in pairs):
                bypasses.append(f"{path.name}:{node.lineno}")
    assert bypasses == []
