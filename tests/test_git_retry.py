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
    ("fatal: Unable to create '/srv/owner's-clones/repo/.git/index.lock': File exists.\n", True),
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


def test_a_worktree_add_is_not_replayed_when_its_target_appears_during_the_backoff(tmp_path, monkeypatch):
    target = tmp_path / "wt"
    monkeypatch.setattr(git_retry, "sleep", lambda s: target.mkdir())
    assert len(add_attempts(tmp_path, str(target), "HEAD")) == 1


def test_a_worktree_add_b_is_not_replayed_when_its_branch_appears_during_the_backoff(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(git_retry, "sleep", lambda s: sh(repo.repo, "git", "branch", "late"))
    assert len(add_attempts(repo.repo.parent, "-b", "late", str(tmp_path / "w"), "main")) == 1


def test_a_failed_branch_lookup_is_not_proof_that_the_branch_is_free(tmp_path, monkeypatch):
    monkeypatch.setattr(git_retry, "sleep", lambda s: None)
    calls = []

    def runner(argv, **kw):
        if "show-ref" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: not a git repository")
        calls.append(argv)
        return lock_failure(argv)
    git_retry.run(["git", "-C", str(tmp_path), "worktree", "add", "-b", "x", str(tmp_path / "w"), "main"],
                  runner=runner, log=lambda m: None)
    assert len(calls) == 1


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


def test_a_saved_update_carries_its_deadline_into_the_held_lock_fetch(repo, tmp_path, monkeypatch):
    new = push_new_commit(repo, tmp_path)
    sh(repo.origin, "git", "update-ref", "refs/pull/7/head", new)
    lock_file(repo)
    clock = Time(monkeypatch, start=time.time())
    fetches = []

    def runner(argv, **kw):
        fetches.append(argv)
        done = subprocess.run(argv, **kw)
        clock.now += 0.4
        return done
    saved = "a" * 40
    merger = merge.Merger.__new__(merge.Merger)
    merger.state, merger.pr, merger.env = str(tmp_path / "state"), 7, SimpleNamespace(dirs=SimpleNamespace(clone=str(repo.repo)))
    (tmp_path / "state").mkdir()
    merger.save_update({"accepted": saved, "head": saved, "base": "main", "count": 0,
                        "deadline": clock.now + 1.2, "response": "accepted"})
    monkeypatch.setattr(session, "run_process", runner)
    monkeypatch.setattr(merge.time, "time", lambda: clock.now)
    monkeypatch.setattr(merger, "read_head", lambda deadline: "b" * 40, raising=False)
    monkeypatch.setattr(merge.time, "sleep", lambda s: clock.slept.append(s))
    result = merger.settle_pending_update(saved)
    assert result["reason"] == "update_unverified"
    assert len(fetches) == 1 and "fetch" in fetches[0] and clock.slept == []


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


def real_fetch_runner(clock, calls, start):
    """A runner that runs the real command and charges 50 s of the fake clock to each attempt."""
    def runner(argv, **kw):
        calls.append((clock.now - start, kw["timeout"]))
        done = subprocess.run(argv, **{**kw, "timeout": 30})
        clock.now += 50
        return done
    return runner


def test_the_intake_fetch_takes_its_timeout_in_total_against_a_held_lock(repo, tmp_path, monkeypatch):
    push_new_commit(repo, tmp_path)
    lock_file(repo)
    clock = Time(monkeypatch)
    start, calls = clock.now, []
    monkeypatch.setattr(session, "run_process", real_fetch_runner(clock, calls, start))
    monkeypatch.setattr(notify, "log", lambda m: None)
    assert intake.git_read(str(repo.repo), "fetch", "-q", "origin", timeout=120) is None
    assert calls == [(0, 120), (51, 69), (103, 17)]
    assert all(began + left <= 120 for began, left in calls)


def test_time_passing_before_the_first_attempt_shrinks_its_timeout(monkeypatch):
    now, calls = [1000.0], []

    def ticking():   # every read of the clock costs 5 s
        now[0] += 5
        return now[0] - 5
    monkeypatch.setattr(git_retry, "clock", ticking)
    monkeypatch.setattr(session, "run_process", lambda argv, **kw: calls.append(kw["timeout"]) or subprocess.CompletedProcess(argv, 0, "", ""))
    git_retry.run(["git", "-C", "/r", "fetch"], timeout=120)
    assert calls == [115.0]


def test_the_time_spent_logging_a_retry_is_charged_to_the_budget(repo, tmp_path, monkeypatch):
    push_new_commit(repo, tmp_path)
    lock_file(repo)
    clock = Time(monkeypatch)
    start, calls = clock.now, []
    monkeypatch.setattr(session, "run_process", real_fetch_runner(clock, calls, start))
    monkeypatch.setattr(notify, "log", lambda m: setattr(clock, "now", clock.now + 69))   # a slow log write
    assert intake.git_read(str(repo.repo), "fetch", "-q", "origin", timeout=120) is None
    assert calls == [(0, 120)] and clock.slept == []


# --- every tick-path fetch and worktree change goes through the helper ----------------------------------------------
SUBPROCESS_CALLS = {"run", "run_process", "Popen", "call", "check_call", "check_output"}
WORKTREE_CHANGES = ("add", "remove", "prune")


def bypasses(source):
    """Line numbers of git fetch / worktree add|remove|prune subprocess calls that skip git_retry."""
    tree = ast.parse(source)
    modules, functions, parents = {"subprocess", "session"}, set(), {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "subprocess")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess" or (node.module or "").split(".")[-1] == "session":
                functions.update(a.asname or a.name for a in node.names if a.name in SUBPROCESS_CALLS)
            modules.update(a.asname or a.name for a in node.names if a.name in ("subprocess", "session"))

    def strings(nodes):
        return [n.value for node in nodes for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]

    def forwarded(call, name):
        """The words each caller passes through the *NAME parameter of the function around CALL."""
        outer = parents.get(call)
        while outer is not None and not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
            outer = parents.get(outer)
        if outer is None or outer.args.vararg is None or outer.args.vararg.arg != name:
            return []
        return [strings(c.args) for c in ast.walk(tree)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == outer.name]

    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not ((isinstance(func, ast.Attribute) and func.attr in SUBPROCESS_CALLS and isinstance(func.value, ast.Name)
                 and func.value.id in modules) or (isinstance(func, ast.Name) and func.id in functions)):
            continue
        argv = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "args"), None)
        if not isinstance(argv, (ast.List, ast.Tuple)):
            continue
        variants = [[]]   # the literal words, with each *NAME expanded in place by every caller's words
        for e in argv.elts:
            if isinstance(e, ast.Constant) and isinstance(e.value, str):
                variants = [v + [e.value] for v in variants]
            elif isinstance(e, ast.Starred) and isinstance(e.value, ast.Name):
                variants = [v + w for v in variants for w in forwarded(node, e.value.id) or [[]]]
        for words in variants:
            if "git" in words[:6] and ("fetch" in words or any(
                    a == "worktree" and b in WORKTREE_CHANGES for a, b in zip(words, words[1:]))):
                found.append(node.lineno)
                break
    return found


@pytest.mark.parametrize("source", [
    'import subprocess\nsubprocess.run(["git", "fetch"])',
    'import subprocess\nsubprocess.run(("git", "-C", d, "fetch"))',
    'import subprocess as sp\nsp.check_output(["git", "worktree", "add", p])',
    'from subprocess import run as go\ngo(["git", "worktree", "prune"])',
    'from . import session as s\ns.run_process(["git", "fetch"])',
    'from .session import run_process\nrun_process(["git", "worktree", "remove", p])',
    'import subprocess\nsubprocess.run(args=["git", "fetch"])',
    'from . import session\ndef run(*args):\n    return session.run_process(["git", "-C", d, *args])\nrun("fetch", "-q")',
    'from . import session\ndef run(*args):\n    return session.run_process(["git", *args])\nrun("worktree", "add", p)',
    'from . import session\ndef run(*args):\n    return session.run_process(["git", "worktree", *args, "--force", p])\nrun("remove")'])
def test_the_bypass_guard_flags_representative_bypasses(source):
    assert bypasses(source)


@pytest.mark.parametrize("source", [
    'import subprocess\nsubprocess.run(["git", "status"])',
    'from . import session\ndef run(*args):\n    return session.run_process(["git", *args])\nrun("rev-parse", "HEAD")',
    'from . import git_retry\ngit_retry.run(["git", "fetch"])'])
def test_the_bypass_guard_passes_other_calls(source):
    assert bypasses(source) == []


def test_no_fetch_or_worktree_change_bypasses_the_helper():
    root = Path(__file__).resolve().parents[1] / "baton"
    found = [f"{path.name}:{line}" for path in sorted(root.glob("*.py"))
             if path.name not in ("nightly.py", "migrate.py", "git_retry.py") for line in bypasses(path.read_text())]
    assert found == []
