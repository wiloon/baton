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


def git(wt, *args):
    return sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args)


def test_a_staged_codex_artifact_alone_is_unstaged_so_the_redo_starts_with_a_clean_index(repo, tmp_path):
    (repo / ".baton-codex-abc").mkdir()
    (repo / ".baton-codex-abc" / "a.md").write_text("artifact\n")
    git(repo, "add", "-f", ".baton-codex-abc")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert result.ok and not (repo / ".baton-codex-abc").exists()
    assert git(repo, "diff", "--cached", "--name-only") == "" and git(repo, "status", "--porcelain") == ""


def test_a_staged_codex_artifact_is_not_part_of_the_backup(repo, tmp_path):
    (repo / "tracked.txt").write_text("changed\n")
    (repo / ".baton-codex-abc").mkdir()
    (repo / ".baton-codex-abc" / "a.md").write_text("artifact\n")
    git(repo, "add", "-f", ".baton-codex-abc")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert result.ok and result.backup
    assert git(repo, "ls-tree", "-r", "--name-only", result.backup) == "tracked.txt"
    assert git(repo, "diff", "--cached", "--name-only") == ""


def make_submodule(tmp_path, repo):
    sub = tmp_path / "sub-origin"
    sub.mkdir()
    sh(sub, "git", "init", "-q")
    (sub / "f.txt").write_text("sub\n")
    sh(sub, "git", "add", "-A")
    git(sub, "commit", "-q", "-m", "sub")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
    git(repo, "commit", "-q", "-m", "add submodule")
    return repo / "mod"


@pytest.mark.parametrize("hide", [False, True])
def test_a_dirty_submodule_is_never_reset_and_the_discard_hands_off(repo, tmp_path, hide):
    mod = make_submodule(tmp_path, repo)
    (mod / "f.txt").write_text("unsaved submodule edit\n")
    sh(repo, "git", "config", "submodule.recurse", "true")
    if hide:
        sh(repo, "git", "config", "diff.ignoreSubmodules", "all")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "submodule" in result.error
    assert (mod / "f.txt").read_text() == "unsaved submodule edit\n"


def test_a_provisioned_file_committed_in_head_hands_the_discard_off_and_deletes_nothing(repo, tmp_path):
    (repo / ".env.local").write_text("KEY=1\n")
    git(repo, "add", ".env.local")
    git(repo, "commit", "-q", "-m", "commit the env file")
    from baton import restart
    restart.remember_provisioned(repo, [".env.local"])
    (repo / ".env.local").write_text("SECRET=2\n")
    (repo / "tracked.txt").write_text("edited\n")
    (repo / "new.txt").write_text("new\n")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and result.edits and "nothing was deleted" in result.error
    assert result.backup == "" and not list((tmp_path / "logs").iterdir())
    assert (repo / ".env.local").read_text() == "SECRET=2\n"
    assert (repo / "tracked.txt").read_text() == "edited\n" and (repo / "new.txt").is_file()


def test_a_head_move_during_the_tree_comparison_is_caught_before_the_reset(repo, tmp_path, monkeypatch):
    (repo / "tracked.txt").write_text("changed\n")
    seen = {"n": 0}

    def hook(index, label):
        if label == "git write-tree":
            seen["n"] += 1
            if seen["n"] == 4:   # the last comparison call of verify
                git(repo, "commit", "-q", "--allow-empty", "-m", "moved")

    monkeypatch.setattr(recovery_step, "FAULT", hook)
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "HEAD changed" in result.error
    assert (repo / "tracked.txt").read_text() == "changed\n"


def test_a_failed_backup_publication_is_not_reported_as_a_backup(repo, tmp_path, monkeypatch):
    (repo / "tracked.txt").write_text("changed\n")

    def hook(index, label):
        if label == "git update-ref":
            raise discard.restart.Failed("git update-ref: injected")

    monkeypatch.setattr(recovery_step, "FAULT", hook)
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and result.backup == "" and result.edits


# --- an operation left in progress is refused, never aborted (#454) -----------------------------

def stop_in(repo, operation):
    """Leave OPERATION stopped on a conflict in REPO; returns its HEAD."""
    ident = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    base = sh(repo, "git", "rev-parse", "HEAD")
    sh(repo, "git", "checkout", "-q", "-b", "side")
    (repo / "tracked.txt").write_text("side\n")
    sh(repo, "git", *ident, "commit", "-qam", "side")
    sh(repo, "git", "checkout", "-q", "-b", "work", base)
    (repo / "tracked.txt").write_text("work\n")
    sh(repo, "git", *ident, "commit", "-qam", "work")
    subprocess.run(["git", "-C", str(repo), *ident, operation, "side"], capture_output=True)
    return sh(repo, "git", "rev-parse", "HEAD")


@pytest.mark.parametrize("operation, state", [("rebase", "rebase-merge"), ("merge", "MERGE_HEAD")])
def test_an_operation_in_progress_fails_the_discard_and_changes_nothing(repo, tmp_path, operation, state):
    head = stop_in(repo, operation)
    status = sh(repo, "git", "status", "--porcelain")
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "in progress" in result.error and state in result.error
    assert "nothing was deleted" in result.error
    assert result.backup == "" and result.patch == ""
    assert sh(repo, "git", "for-each-ref", "refs/baton") == ""
    assert sh(repo, "git", "rev-parse", "HEAD") == head and sh(repo, "git", "status", "--porcelain") == status
    assert Path(sh(repo, "git", "rev-parse", "--path-format=absolute", "--git-path", state)).exists()


def test_a_failed_git_probe_of_the_operation_state_fails_the_discard(repo, tmp_path, monkeypatch):
    (repo / "tracked.txt").write_text("changed\n")
    real = discard.session.run_process
    commands = []

    def run(cmd, *args, **kwargs):
        commands.append(cmd)
        if "--git-path" in cmd and "MERGE_HEAD" in cmd:
            return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: broken")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(discard.session, "run_process", run)
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "could not be read" in result.error and "MERGE_HEAD" in result.error
    assert "nothing was deleted" in result.error and result.backup == ""
    assert not [c for c in commands if "reset" in c or "update-ref" in c]
    assert (repo / "tracked.txt").read_text() == "changed\n"


def test_an_unreadable_operation_marker_fails_the_discard(repo, tmp_path, monkeypatch):
    (repo / "tracked.txt").write_text("changed\n")
    real = discard.os.lstat

    def lstat(path, *args, **kwargs):
        if str(path).endswith("rebase-merge"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(discard.os, "lstat", lstat)
    result = discarded(repo, tmp_path / "logs" / "run.jsonl")
    assert not result.ok and "rebase-merge" in result.error and "Permission denied" in result.error
    assert result.backup == "" and (repo / "tracked.txt").read_text() == "changed\n"
