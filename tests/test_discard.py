"""#435 Step 2: archive the uncommitted part of an interrupted run, then reset the worktree."""
from pathlib import Path
import subprocess

import pytest

from baton import discard, recovery_step
from conftest import sh


@pytest.fixture
def repo(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    sh(wt, "git", "init", "-q")
    (wt / "tracked.txt").write_text("one\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "first")
    (tmp_path / "logs").mkdir()
    return wt


def discarded(wt, log):
    """One discard with its in-progress entry, as dev.discard_run runs it."""
    step = recovery_step.Step(recovery_step.Interruptions(Path(wt).parent / "record.json"), 300, wt)
    step.begin("interrupted", "codex", "m", str(log), False)
    return discard.discard(wt, log, step)


def test_tracked_and_untracked_edits_are_saved_as_a_patch_and_the_tree_is_reset(repo, tmp_path):
    head = sh(repo, "git", "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("one\ntwo\n")
    (repo / "new.txt").write_text("brand new\n")
    (repo / ".baton-codex-abc").mkdir()
    (repo / ".baton-codex-abc" / "artifact.md").write_text("artifact\n")
    log = tmp_path / "logs" / "run-dev.jsonl"
    result = discarded(repo, log)
    assert result.ok and result.patch == str(tmp_path / "logs" / "run-dev.uncommitted.patch")
    text = Path(result.patch).read_text()
    assert "+two" in text and "brand new" in text and "artifact" not in text
    assert sh(repo, "git", "status", "--porcelain") == "" and sh(repo, "git", "rev-parse", "HEAD") == head
    assert not (repo / ".baton-codex-abc").exists() and not (repo / "new.txt").exists()
    assert not list((tmp_path / "logs").glob("*.index"))
    # The patch applies to the committed tree: it is the whole uncommitted part.
    sh(repo, "git", "apply", result.patch)
    assert (repo / "tracked.txt").read_text() == "one\ntwo\n" and (repo / "new.txt").is_file()


def test_a_clean_tree_writes_no_patch(repo, tmp_path):
    (repo / ".baton-codex-abc").mkdir()
    (repo / ".baton-codex-abc" / "artifact.md").write_text("artifact\n")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert result.ok and result.patch == ""
    assert not list((tmp_path / "logs").iterdir()) and not (repo / ".baton-codex-abc").exists()


def test_a_failed_export_is_noted_and_the_discard_goes_on_with_the_backup(repo, tmp_path):
    (repo / "tracked.txt").write_text("changed\n")
    result = discarded(repo, tmp_path / "no-such-dir" / "run.jsonl")
    assert result.ok and result.patch == "" and "no-such-dir" in result.note
    assert (repo / "tracked.txt").read_text() == "one\n"
    assert sh(repo, "git", "diff", "HEAD", result.backup) and sh(repo, "git", "rev-parse", "--verify", result.backup)


def test_an_untracked_nested_repository_fails_the_clean_check(repo, tmp_path):
    nested = repo / "nested"
    nested.mkdir()
    sh(nested, "git", "init", "-q")
    (nested / "f.txt").write_text("x\n")
    sh(nested, "git", "add", "-A")
    sh(nested, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "n")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "still dirty" in result.error and (nested / "f.txt").is_file()


def test_an_untracked_edit_is_archived_even_when_git_hides_untracked_files(repo, tmp_path):
    sh(repo, "git", "config", "status.showUntrackedFiles", "no")
    (repo / "new.txt").write_text("brand new\n")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert result.ok and "brand new" in Path(result.patch).read_text()
    assert not (repo / "new.txt").exists()


def test_a_staged_change_with_a_restored_working_copy_is_archived_too(repo, tmp_path):
    (repo / "second.txt").write_text("base\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "second")
    (repo / "tracked.txt").write_text("staged only\n")
    sh(repo, "git", "add", "tracked.txt")
    (repo / "tracked.txt").write_text("one\n")   # the working copy is back at HEAD
    (repo / "second.txt").write_text("base\nworking edit\n")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    text = Path(result.patch).read_text()
    assert result.ok and "+staged only" in text and "+working edit" in text
    assert sh(repo, "git", "status", "--porcelain") == ""
