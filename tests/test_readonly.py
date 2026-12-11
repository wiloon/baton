"""Read-only runs are compared with a baseline taken before the run (#711), through dispatch.

The worktree already holds an untracked file and a modified tracked file before every run: an
unchanged run passes with that dirt in place, a changed one fails naming what it touched.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from baton import common, dispatch, readonly
from baton.common import Request, RestoreFailed
from conftest import grok_stream
from test_agents import CODEX_STREAM, claude_stream
from test_dispatch import runner   # the dispatch fixture: fake CLIs and a real git worktree

PASS = "fine\nREVIEW: pass"
CHANGED = "RESULT: failed Claude changed files in a read-only review: "
RESTORED = readonly.RESET + readonly.DIRT_REMOVED

# Runs shell commands in the worktree, as the agent would, then the fake claude.
MEDDLE = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
# An identity of its own: a CI host has none configured, and git then refuses to commit or merge.
identity = {{f"GIT_{{who}}_{{what}}": value for who in ("AUTHOR", "COMMITTER")
            for what, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}}
for command in json.loads((fake / "meddle.json").read_text()):
    subprocess.run(command, shell=True, check=False, capture_output=True, env={{**os.environ, **identity}})
os.execv(str(fake / "claude-real"), [str(fake / "claude-real"), *sys.argv[1:]])
"""


def git(wt, *args):
    done = subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def dirty(runner):
    """The runner with a dirty worktree and a `side` branch that conflicts with the branch in `b.txt`."""
    wt = runner.worktree
    for name in ("a.txt", "b.txt"):
        (wt / name).write_text("base\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "files")
    git(wt, "checkout", "-q", "-b", "side")
    (wt / "b.txt").write_text("side\n")
    git(wt, "commit", "-qam", "side")
    git(wt, "checkout", "-q", "-")
    (wt / "b.txt").write_text("ours\n")
    git(wt, "commit", "-qam", "ours")
    (wt / "a.txt").write_text("edited before the run\n")
    (wt / "old.txt").write_text("untracked before the run\n")
    runner.branch, runner.start = git(wt, "symbolic-ref", "HEAD"), git(wt, "rev-parse", "HEAD")
    runner.plan(stream=claude_stream(PASS))
    return runner


def meddle(runner, *commands):
    fake = runner.root / "fake"
    (fake / "claude").rename(fake / "claude-real")
    (fake / "claude").write_text(MEDDLE)
    (fake / "claude").chmod(0o755)
    (fake / "meddle.json").write_text(json.dumps(list(commands)))


def said(out, outcome):
    """True when dispatch's settled outcome carries OUTCOME's text (settle adds the vendor and the log)."""
    return outcome.removeprefix("RESULT: failed ") in out["outcome"]


def launched(runner):
    return (runner.root / "fake" / "calls").exists()


def assert_restored(runner):
    wt = runner.worktree
    assert git(wt, "status", "--porcelain") == ""
    assert (git(wt, "symbolic-ref", "HEAD"), git(wt, "rev-parse", "HEAD")) == (runner.branch, runner.start)
    assert not (wt / ".git" / "MERGE_HEAD").exists()


def assert_dirt_kept(runner):
    wt = runner.worktree
    assert (wt / "a.txt").read_text() == "edited before the run\n"
    assert (wt / "old.txt").read_text() == "untracked before the run\n"


def test_an_unchanged_run_passes_and_the_dirt_stays(dirty):
    out = dirty.run()
    assert (out["outcome"], out["discarded"]) == ("REVIEW: pass", False)
    assert_dirt_kept(dirty)


@pytest.mark.parametrize("command, path", [
    ("echo x > new.txt", "new.txt"),
    ("echo x > old.txt", "old.txt"),
    ("echo more >> a.txt", "a.txt"),
    ("git add a.txt", "a.txt"),
], ids=["creates a file", "overwrites the untracked file", "edits the modified file", "stages a blob"])
def test_a_run_that_changes_a_path_fails_names_it_and_is_restored(dirty, command, path):
    meddle(dirty, command)
    out = dirty.run()
    assert (out["rc"], out["status"], out["reply"]) == (1, "failure", "")
    assert said(out, CHANGED + path + RESTORED)
    assert out["denial_retried"] is False and out["interrupted"] is False
    assert_restored(dirty)


@pytest.mark.parametrize("command, detail", [
    ("git -c user.name=t -c user.email=t@example.invalid commit -qam agent", "HEAD moved"),
    ("git checkout -q -b elsewhere", "branch switched"),
    ("git merge side", "git operation left in progress: MERGE_HEAD"),
], ids=["commits", "switches branch", "leaves a merge"])
def test_a_run_that_moves_git_state_fails_and_is_restored(dirty, command, detail):
    meddle(dirty, command)
    out = dirty.run()
    assert out["status"] == "failure" and said(out, CHANGED + detail + RESTORED)
    assert_restored(dirty)


def test_a_changed_run_that_started_inside_a_merge_is_not_restored(dirty):
    git(dirty.worktree, "stash", "-u")   # a merge needs a.txt untouched
    git(dirty.worktree, "merge", "side")
    assert (dirty.worktree / ".git" / "MERGE_HEAD").exists()
    assert dirty.run()["outcome"] == "REVIEW: pass", "an unchanged run passes and the merge stays"
    meddle(dirty, "echo x > new.txt")
    with pytest.raises(RestoreFailed) as stopped:
        dirty.run()
    assert "started inside a git operation changed the worktree: MERGE_HEAD" in stopped.value.result["restore_check"]
    assert (dirty.worktree / ".git" / "MERGE_HEAD").exists() and (dirty.worktree / "new.txt").exists()


def test_an_adapter_that_writes_a_file_and_raises_leaves_the_worktree_as_it_is(dirty, monkeypatch):
    def boom(request, hours, between=None):
        (dirty.worktree / "new.txt").write_text("x\n")
        raise RuntimeError("adapter died")
    monkeypatch.setattr(dispatch.agents, "run", boom)
    out = dirty.run()
    assert out["status"] == "failure" and said(out, CHANGED + "new.txt" + readonly.LEFT)
    assert (dirty.worktree / "new.txt").exists()
    assert_dirt_kept(dirty)


def failing_git(monkeypatch, when):
    """`git ls-files` fails while WHEN() is true."""
    real = common.git
    monkeypatch.setattr(common, "git", lambda cwd, *args: None if args[0] == "ls-files" and when() else real(cwd, *args))


def test_a_failed_baseline_probe_launches_no_adapter(dirty, monkeypatch):
    failing_git(monkeypatch, lambda: True)
    out = dirty.run()
    assert out["status"] == "failure" and not launched(dirty)
    assert said(out, "git state probe failed before a read-only run: git ls-files --stage -z: failed")


def test_a_failed_probe_after_the_run_is_a_restore_failure(dirty, monkeypatch):
    failing_git(monkeypatch, lambda: launched(dirty))
    with pytest.raises(RestoreFailed) as stopped:
        dirty.run()
    assert "git ls-files --stage -z: failed" in stopped.value.result["restore_check"]
    assert_dirt_kept(dirty)


def test_a_restore_that_cannot_be_verified_is_a_restore_failure(dirty, monkeypatch):
    meddle(dirty, "echo x > new.txt")
    monkeypatch.setattr(readonly, "restore_run", lambda cwd, ref, head: "git reset --hard failed")
    with pytest.raises(RestoreFailed) as stopped:
        dirty.run()
    assert stopped.value.result["restore_check"] == "git reset --hard failed"


def codex_review(runner):
    return (dict(vendor="codex", output=str(runner.root / "review.md")),
            dict(stream=CODEX_STREAM, last="all fine\nREVIEW: pass\n"))


def grok_review(runner):
    return dict(vendor="grok"), dict(stream=grok_stream("REVIEW: pass"))


@pytest.mark.parametrize("adapter, display", [(codex_review, "Codex"), (grok_review, "Grok")])
def test_every_adapter_gets_the_shared_check(dirty, adapter, display, monkeypatch):
    monkeypatch.setattr(dispatch.agents, "preflight", lambda *_: "")
    options, plan = adapter(dirty)
    dirty.plan(**plan)
    assert dirty.run(**options)["outcome"] == "REVIEW: pass"
    assert_dirt_kept(dirty)
    dirty.plan(**plan, dirty=True)
    out = dirty.run(**options)
    assert out["status"] == "failure"
    assert said(out, f"{display} changed files in a read-only review: stray.txt" + RESTORED)
    assert_restored(dirty)


# --- what a run may write ---------------------------------------------------------------------

def request(wt, role, **paths):
    return Request(vendor="grok", role=role, prompt="p", cwd=wt, log=wt.parent / "run.jsonl", minutes=1, **paths)


def test_the_review_artifact_is_writable_and_the_screenshot_input_is_not(dirty):
    wt = dirty.worktree
    artifact, shots = wt / "scratch" / "shots-review.md", wt / "ctx" / "shots"
    shots.mkdir(parents=True)
    (shots / "1.png").write_text("png")
    req = request(wt, "screenshot_review", output=str(artifact), shots_dir=str(shots))
    base = readonly.take(wt, readonly.writable(req))
    artifact.parent.mkdir()
    artifact.write_text("findings\n")
    assert readonly.changes(wt, base) == ""
    (shots / "2.png").write_text("written by the reviewer")
    assert readonly.changes(wt, base) == "ctx/shots/2.png"


def test_a_run_that_writes_screenshots_may_write_its_shots_dir(dirty):
    wt = dirty.worktree
    req = request(wt, "dev", access="readonly", shots_dir=str(wt / "shots"))
    base = readonly.take(wt, readonly.writable(req))
    (wt / "shots").mkdir()
    (wt / "shots" / "1.png").write_text("png")
    assert readonly.changes(wt, base) == ""


def test_a_long_list_of_changed_paths_is_cut(dirty):
    base = readonly.take(dirty.worktree)
    for n in range(25):
        (dirty.worktree / f"n{n:02}.txt").write_text("x")
    listed = readonly.changes(dirty.worktree, base)
    assert listed.startswith("n00.txt, n01.txt") and listed.endswith("n19.txt and 5 more")


def test_a_spec_review_that_commits_fails_and_the_commit_is_undone(dirty):
    dirty.plan(stream=claude_stream("fine\nSPEC: accept"))
    meddle(dirty, "git commit -qam sneaked")
    out = dirty.run("claude", "spec_review")
    assert out["status"] == "failure" and "changed files in a read-only spec review: HEAD moved" in out["outcome"]
    assert out["reply"] == "" and git(dirty.worktree, "rev-parse", "HEAD") == dirty.start


def test_a_spec_review_is_covered_whatever_access_it_asks_for():
    assert readonly.covers(Request(vendor="grok", role="spec_review", prompt="p", cwd=Path("/wt"),
                                   log=Path("/logs/run.jsonl"), minutes=1, access="write"))
    assert not readonly.covers(Request(vendor="grok", role="dev", prompt="p", cwd=Path("/wt"),
                                       log=Path("/logs/run.jsonl"), minutes=1))


def test_a_log_inside_the_worktree_is_refused():
    req = Request(vendor="grok", role="review", prompt="p", cwd=Path("/wt"), log=Path("/wt/logs/run.jsonl"), minutes=1)
    assert readonly.refusal(req) == readonly.LOG_INSIDE
    assert readonly.refusal(Request(vendor="grok", role="review", prompt="p", cwd=Path("/wt"),
                                    log=Path("/logs/run.jsonl"), minutes=1)) == ""
