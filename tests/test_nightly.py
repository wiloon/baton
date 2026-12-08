"""baton.nightly: the repository's nightly hook on main, on its own schedule and worktree, under its own nightly lock (ADR 0029).

What green means is the hook's exit code; a Playwright hook would judge its counts."""
import fcntl
import subprocess
import time

import pytest

from baton import baseline, git_retry, maintenance, nightly
from structured import result_line, write_results_hook


@pytest.fixture
def world(tmp_path):
    """A base clone with an origin/main, and a fake e2e script that reports what it saw."""
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    git = ["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (clone / ".worktreeinclude").write_text("# comment\nweb/.env.local\nmissing/.env\n")
    subprocess.run([*git, "checkout", "-q", "-b", "main"], capture_output=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    subprocess.run([*git, "push", "-q", "origin", "main"], check=True, capture_output=True)

    secrets = tmp_path / "secrets"
    (secrets / "web").mkdir(parents=True)
    (secrets / "web" / ".env.local").write_text("APP_SECRET_KEY=sk_test_x\n")
    hooks = tmp_path / "hooks"
    hooks.mkdir()

    class World:
        state, logs, wt_root = tmp_path / "state", tmp_path / "logs", tmp_path / "wts"
        repo_state = tmp_path / "state" / "repos" / "acme" / "app"
        repo, env_files, seen, notices, root = clone, secrets, tmp_path / "seen", [], tmp_path
        hook = hooks / "nightly"
        exclusive = True

        def script(self, rc=0, output="  50 passed (6.7m)\n"):
            path = self.hook
            path.write_text(f'#!/bin/sh\nls "$1/web/.env.local" > "{self.seen}" && git -C "$1" rev-parse HEAD >> "{self.seen}"\n'
                            f"cat <<'OUT'\n{output}OUT\nexit {rc}\n")
            path.chmod(0o755)

        def run(self):
            for directory in (self.state, self.logs, self.wt_root):
                directory.mkdir(exist_ok=True)
            return nightly.run(state=self.state, gh_repo="acme/app", repo_state=self.repo_state, exclusive=self.exclusive, logs=self.logs,
                               wt_root=self.wt_root, repo=self.repo, env_files=self.env_files, hook=self.hook, tools=None,
                               notify=lambda title, text="": self.notices.append((title, text)),
                               log=lambda message: (self.logs / "runner.log").open("a").write(message + "\n"))

        def advance_origin(self):
            """A new commit on origin/main, so the next fetch must update the remote ref."""
            other = self.root / "other"
            subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True, capture_output=True)
            git = ["git", "-C", str(other), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "next"], check=True)
            subprocess.run([*git, "push", "-q", "origin", "main"], check=True, capture_output=True)

        def runner_log(self):
            return (self.logs / "runner.log").read_text()
    return World()


def test_a_green_night_runs_main_with_the_env_files_and_stays_quiet(world):
    world.script()
    assert world.run() == 0
    seen = world.seen.read_text().splitlines()
    head = subprocess.run(["git", "-C", str(world.repo), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip()
    assert seen[-1] == head
    assert world.notices == []
    assert "nightly rc=0" in world.runner_log() and "50 passed" in world.runner_log()
    assert not (world.wt_root / nightly.WORKTREE).exists()


def test_a_red_night_tells_the_owner_its_last_line_and_keeps_the_log(world):
    world.script(rc=1, output="  1) spec.ts\n  1 failed, 49 passed\n\n")
    assert world.run() == 1
    title, text = world.notices[0]
    assert "nightly" in title and "1 failed, 49 passed" in text
    log = next(world.logs.glob("*-nightly.log"))
    assert "spec.ts" in log.read_text() and str(log) in text
    assert not (world.wt_root / nightly.WORKTREE).exists()


def test_no_nightly_hook_means_nothing_runs(world):
    world.hook = None
    assert world.run() == 0
    assert not world.wt_root.exists() or not (world.wt_root / nightly.WORKTREE).exists()
    assert world.notices == [] and "no nightly hook" in world.runner_log()


def hold(world, repo, name="lock"):
    path = world.state / "repos" / repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    file = open(path, "w")
    fcntl.flock(file, fcntl.LOCK_EX)
    return file


def test_an_exclusive_night_is_skipped_while_its_own_repository_is_busy(world):
    world.script()
    with hold(world, "acme/app"):
        assert world.run() == nightly.BUSY
        assert maintenance.admit(world.state, maintenance.nightly_lock(world.state, "acme/app")).lock is not None
    assert not world.seen.exists() and world.notices == []
    assert "nightly: repository busy; skipped tonight" in world.runner_log()
    assert world.run() == 0   # none left held


@pytest.mark.parametrize("exclusive", [True, False])
def test_a_second_night_of_the_repository_is_skipped(world, exclusive):
    world.script()
    world.exclusive = exclusive
    with hold(world, "acme/app", "nightly.lock"):
        assert world.run() == nightly.BUSY
        assert maintenance.admit(world.state, maintenance.repository_lock(world.state, "acme/app")).lock is not None
    assert not world.seen.exists() and world.notices == []
    assert "nightly: nightly lock busy; skipped tonight" in world.runner_log()


@pytest.mark.parametrize("repo", ["acme/shop", "gone/repo"])
@pytest.mark.parametrize("exclusive", [True, False])
def test_another_repositorys_tick_does_not_stop_the_night(world, repo, exclusive):
    world.script()
    world.exclusive = exclusive
    with hold(world, repo):
        assert world.run() == 0
    assert world.seen.exists() and world.notices == []


def test_an_exclusive_night_excludes_its_own_ticks_and_only_those(world, monkeypatch):
    world.script()
    seen = []
    original = nightly.subprocess.run

    def probing(command, *args, **kwargs):
        if command[0] == str(world.hook):
            seen.extend(maintenance.admit(world.state, maintenance.repository_lock(world.state, repo)).lock is not None
                        for repo in ("acme/app", "acme/shop"))
        return original(command, *args, **kwargs)
    monkeypatch.setattr(nightly.subprocess, "run", probing)
    assert world.run() == 0
    assert seen == [False, True]


def test_a_non_exclusive_night_runs_alongside_its_own_ticks(world):
    world.script()
    world.exclusive = False
    with hold(world, "acme/app"), hold(world, "acme/shop"):
        assert world.run() == 0
    assert world.seen.exists() and world.notices == []


def test_a_non_exclusive_night_leaves_every_repository_lock_to_ticks(world, monkeypatch):
    world.script()
    world.exclusive = False
    seen = []
    original = nightly.subprocess.run

    def probing(command, *args, **kwargs):
        if command[0] == str(world.hook):
            seen.extend(maintenance.admit(world.state, maintenance.repository_lock(world.state, repo)).lock is not None
                        for repo in ("acme/app", "acme/shop"))
        return original(command, *args, **kwargs)
    monkeypatch.setattr(nightly.subprocess, "run", probing)
    assert world.run() == 0
    assert seen == [True, True]


def test_the_night_holds_its_nightly_lock_while_the_hook_runs(world, monkeypatch):
    world.script()
    held = []
    original = nightly.subprocess.run

    def probing(command, *args, **kwargs):
        if command[0] == str(world.hook):
            held.append(maintenance.held(maintenance.nightly_lock(world.state, "acme/app")))
        return original(command, *args, **kwargs)
    monkeypatch.setattr(nightly.subprocess, "run", probing)
    assert world.run() == 0
    assert held == [True]
    assert not maintenance.held(maintenance.nightly_lock(world.state, "acme/app"))


def test_a_nightly_fetch_is_retried_on_a_held_git_lock(world, monkeypatch):
    world.script()
    world.advance_origin()
    lock = world.repo / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    monkeypatch.setattr(git_retry, "sleep", lambda seconds: lock.unlink(missing_ok=True))
    assert world.run() == 0
    assert world.seen.exists() and world.notices == []


def test_a_git_lock_held_past_the_retries_ends_the_night(world, monkeypatch):
    world.script()
    world.advance_origin()
    lock = world.repo / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    monkeypatch.setattr(git_retry, "sleep", lambda seconds: None)
    assert world.run() == 1
    assert not world.seen.exists()
    assert "could not set up the worktree" in world.runner_log()
    assert world.notices[0][0] == "nightly could not start"


def test_a_non_lock_fetch_failure_ends_the_night(world):
    world.script()
    subprocess.run(["git", "-C", str(world.repo), "remote", "set-url", "origin", str(world.root / "missing.git")], check=True)
    assert world.run() == 1
    assert "could not set up the worktree" in world.runner_log()


def test_maintenance_stops_the_night_before_any_lock(world):
    world.script()
    world.state.mkdir()
    (world.state / "maintenance").write_text('{"expires": 9999999999, "reason": "deploy", "id": "x"}')
    assert world.run() == 0
    assert not world.seen.exists() and "maintenance (deploy)" in world.runner_log()
    assert not maintenance.nightly_lock(world.state, "acme/app").exists()


def test_a_worktree_left_by_a_crash_does_not_stop_the_next_night(world):
    world.script()
    world.wt_root.mkdir()
    subprocess.run(["git", "-C", str(world.repo), "worktree", "add", "-q", "--detach",
                    str(world.wt_root / nightly.WORKTREE), "origin/main"], check=True)
    assert world.run() == 0


def line(title, status):
    return result_line(title=title, status=status)


def results_hook(world, lines, rc=0):
    """A nightly hook that writes LINES to the results file the runner names."""
    write_results_hook(world.hook, lines, rc)


def head(world):
    return subprocess.run(["git", "-C", str(world.repo), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip()


def test_a_night_records_the_structured_result_of_its_actual_head(world):
    results_hook(world, [line("adds", "passed"), line("adds", "passed"), line("drops", "failed"), "BATON-CHECKS complete"], rc=1)
    assert world.run() == 1
    record = baseline.load_nightly(world.repo_state)
    assert record["sha"] == head(world) and record["rc"] == 1 and record["complete"] is True
    assert 0 <= time.time() - record["completed_at"] < 60
    assert record["coverage"] == [["e2e", "chromium"]]
    assert [o["status"] for o in record["observations"]] == ["passed", "passed", "failed"]
    assert record["observations"][2]["error"]["site"] == "e2e/a.spec.ts:10"
    assert "nightly rc=1" in world.runner_log() and world.notices   # log and notification as before


def test_a_later_night_replaces_the_record(world):
    results_hook(world, [line("adds", "passed")])
    assert world.run() == 0
    first = baseline.load_nightly(world.repo_state)
    world.advance_origin()
    results_hook(world, [line("other", "passed")])
    assert world.run() == 0
    second = baseline.load_nightly(world.repo_state)
    assert second["sha"] != first["sha"] and [o["identity"][3] for o in second["observations"]] == ["other"]
    assert [p.name for p in baseline.nightly_path(world.repo_state).parent.iterdir() if "nightly-result" in p.name] \
        == [baseline.nightly_path(world.repo_state).name]


def test_a_night_without_evidence_records_that(world):
    world.script()
    assert world.run() == 0
    record = baseline.load_nightly(world.repo_state)
    assert (record["observations"], record["complete"], record["coverage"]) == ([], False, [])


def test_a_night_with_an_invalid_record_is_not_usable(world):
    results_hook(world, [line("adds", "passed"), line("adds", "passed"), "BATON-TEST {not json", "BATON-CHECKS complete"])
    assert world.run() == 0
    record = baseline.load_nightly(world.repo_state)
    assert record["invalid"] == 1
    assert baseline.nightly_observations(record, record["sha"], record["completed_at"],
                                         ("e2e", "chromium", "e2e/a.spec.ts", "adds")) is None


def test_a_night_that_could_not_start_records_nothing(world):
    world.repo = world.root / "nowhere"
    results_hook(world, [line("adds", "passed")])
    assert world.run() == 1
    assert baseline.load_nightly(world.repo_state) is None


def test_a_hook_that_moves_head_leaves_no_usable_evidence(world):
    write_results_hook(world.hook, [line("adds", "passed"), line("adds", "passed"), "BATON-CHECKS complete"], rc=1,
                       after='git -C "$1" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m moved')
    assert world.run() == 1
    record = baseline.load_nightly(world.repo_state)
    assert (record["observations"], record["complete"], record["coverage"]) == ([], False, [])
    assert baseline.nightly_observations(record, record["sha"], record["completed_at"],
                                         ("e2e", "chromium", "e2e/a.spec.ts", "adds")) is None
    assert "HEAD moved" in world.runner_log()


def test_an_evidence_failure_supersedes_a_usable_record_and_reaches_the_report(world):
    results_hook(world, [line("adds", "passed"), line("adds", "passed"), "BATON-CHECKS complete"])
    assert world.run() == 0
    usable = baseline.load_nightly(world.repo_state)
    identity = ("e2e", "chromium", "e2e/a.spec.ts", "adds")
    assert baseline.nightly_observations(usable, usable["sha"], usable["completed_at"], identity) is not None
    world.hook.write_text('#!/bin/sh\nmkdir "$VERIFY_RESULTS"\ntouch "$VERIFY_RESULTS/x"\necho "  1 failed"\nexit 1\n')
    assert world.run() == 1
    record = baseline.load_nightly(world.repo_state)
    assert record["sha"] == usable["sha"] and record["observations"] == [] and record["complete"] is False
    assert baseline.nightly_observations(record, record["sha"], record["completed_at"], identity) is None
    assert "nightly rc=1" in world.runner_log()
    title, text = world.notices[0]
    assert title == "nightly is not green" and "1 failed" in text


def test_readable_evidence_that_cannot_be_discarded_is_not_usable(world, monkeypatch):
    results_hook(world, [line("adds", "passed"), line("adds", "passed"), "BATON-CHECKS complete"], rc=1)
    real = nightly.Path.unlink

    def unlink(self, missing_ok=False):
        if self.suffix == ".results":
            raise PermissionError("no")
        real(self, missing_ok=missing_ok)
    monkeypatch.setattr(nightly.Path, "unlink", unlink)
    assert world.run() == 1
    record = baseline.load_nightly(world.repo_state)
    assert (record["observations"], record["complete"], record["coverage"]) == ([], False, [])
    assert "could not discard" in world.runner_log()
