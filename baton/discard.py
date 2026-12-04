"""Discard the uncommitted part of an interrupted run (#435, ADR 0015).

Keep every commit, save the uncommitted edits (tracked and untracked files, not ignored ones) in a
Git backup under refs/baton/backup/issue-N/ (ADR 0023), export it as a patch next to the run's
log, then reset the worktree to HEAD, but only while the worktree still equals the backup. The
runner never commits for an agent: a half-done edit is unverified, and no later run is given the
patch. Every git command and record write goes through the `Step` (#487).
"""

from dataclasses import dataclass
import glob
import os
from pathlib import Path
import shutil

from . import restart, session
from .common import GitProbeFailed, git_operations

CODEX_DIR = ".baton-codex-*"


@dataclass
class Discarded:
    ok: bool
    patch: str = ""      # the saved patch, "" when there were no uncommitted edits
    error: str = ""      # the failed operation and its error, when not ok
    backup: str = ""     # the backup ref, "" when there were no uncommitted edits
    note: str = ""       # a non-fatal problem (the patch export failed)
    edits: bool = False  # uncommitted edits were found (saved or not)
    superproject_only: bool = False  # submodule edits were found after publishing the backup


def _failed(done, what):
    return f"{what}: {done.stderr.decode(errors='replace').strip() or f'exit {done.returncode}'}"


def _plain(wt, *args, **env):
    done = session.run_process(["git", "-C", str(wt), *args], capture_output=True)
    if done.returncode:
        raise restart.Failed(_failed(done, f"git {args[0]}"))
    return done.stdout


def dirty(wt, raw=_plain, exclude=None):
    """The porcelain lines of uncommitted edits, less the Codex artifact directory. Raises
    restart.Failed. RAW(wt, *args) runs git (a Step's, inside a discard)."""
    if exclude is None:
        exclude = restart.provisioned_excludes(wt, require_untracked=True)
    out = raw(wt, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
              *restart.pathspecs(exclude))
    entries = [e for e in out.decode(errors="replace").split("\0") if e]
    return [e for e in entries if not e[3:].startswith(".baton-codex-")]


def dirty_submodules(wt, raw):
    """The submodules with uncommitted edits inside them (tracked or untracked), whatever the Git
    configuration hides. Their files are not part of a backup, which holds only the commit ID."""
    out = raw(wt, "status", "--porcelain=v2", "-z", "--ignore-submodules=none")
    found = []
    for entry in out.decode(errors="replace").split("\0"):
        fields = entry.split(" ", 8)
        if len(fields) == 9 and fields[0] in ("1", "2") and fields[2].startswith("S") and fields[2][2:] != "..":
            found.append(fields[8])
    return found


def unstage_artifacts(wt, step):
    """Take the Codex artifact directory out of the index: it is deleted from disk, never kept."""
    step.git(wt, "reset", "-q", "HEAD", "--", CODEX_DIR)


def patch_path(log):
    log = Path(log)
    return log.with_name(log.stem + ".uncommitted.patch")


def export(wt, log, step, head, saved):
    """The ADR 0015 patch, from the backup commits: the staged part, then the working-tree part."""
    target = patch_path(log)
    staged = step.raw(wt, "diff", "--binary", head, saved.first)
    content = step.raw(wt, "diff", "--binary", head, saved.second)
    if staged:
        content = b"# staged changes\n" + staged + b"\n# working tree changes\n" + content
    if not content.strip():
        raise restart.Failed("git diff produced an empty patch for uncommitted edits")
    try:
        target.write_bytes(content)
    except OSError as exc:
        raise restart.Failed(f"writing {target}: {exc}") from exc
    return str(target)


def same_head(wt, step, entry):
    return (step.git(wt, "branch", "--show-current") == entry["branch"]
            and step.git(wt, "rev-parse", "HEAD") == entry["head"])


def verify(wt, step, entry, saved, exclude):
    """Return a dirty submodule's name, or raise Failed if the trees, branch or HEAD changed."""
    if not same_head(wt, step, entry):
        raise restart.Failed("the branch or HEAD changed after the backup; nothing was deleted")
    if (step.git(wt, "write-tree") != saved.staged
            or restart.scratch_tree(wt, step.git, exclude) != saved.full):
        raise restart.Failed("the worktree changed after the backup; nothing was deleted")
    sub = dirty_submodules(wt, step.raw)
    if sub:
        return sub[0]
    if not same_head(wt, step, entry):
        raise restart.Failed("the branch or HEAD changed during the comparison; nothing was deleted")


def clean_untracked(wt, step, provisioned):
    if not provisioned:
        step.git(wt, "clean", "-fd")
        return
    # An exclude on its own can still let git clean remove an entire untracked parent directory.
    files = step.raw(wt, "ls-files", "--others", "--exclude-standard", "-z", *restart.pathspecs(provisioned))
    paths = [f":(top,literal){os.fsdecode(path)}" for path in files.split(b"\0") if path]
    if paths:
        step.git(wt, "clean", "-fd", "--", *paths, *provisioned)


def discard(wt, log, step):
    """Back up, reset and verify WT, the in-progress entry of STEP being its intent. LOG is the
    interrupted run's log: the patch lands beside it. Failed errors become a not-ok result."""
    saved, ref, patch, note = None, "", "", ""
    found = False
    try:
        # An operation in progress (a rebase's detached HEAD is not necessarily the commit to keep) or
        # state that cannot be read is the owner's: nothing is backed up, aborted or reset (#454).
        def probe(cwd, *args):
            try:
                return step.git(cwd, *args)
            except restart.Failed as exc:   # only git's own failure: a runner stop must still propagate
                raise GitProbeFailed(f"git {' '.join(args)}: {str(exc).partition(': ')[2] or exc}") from exc

        if present := git_operations(wt, git=probe):
            return Discarded(False, error=f"a git operation is in progress ({', '.join(present)}); nothing was deleted")
        entry = step.entry
        provisioned = restart.provisioned_excludes(wt, step.git, require_untracked=True)
        exclude = (f":(exclude){CODEX_DIR}", *provisioned)
        unstage_artifacts(wt, step)
        found = bool(dirty(wt, step.raw, provisioned))   # known before the snapshot, so a failed one still reports edits
        saved = restart.snapshot(wt, entry["head"], step.git, exclude)
        if saved is not None:
            found = True
            sub = dirty_submodules(wt, step.raw)
            if sub:   # before any ref is published: nothing is claimed saved
                raise restart.Failed(f"the submodule {sub[0]} has uncommitted edits a backup cannot hold; nothing was deleted")
        if saved is None:
            step.note(clean=True)
        else:
            planned = restart.backup_ref(step.issue, saved.second)
            step.note(ref=planned, staged=saved.staged, full=saved.full, first=saved.first, second=saved.second)
            step.git(wt, "update-ref", planned, saved.second)
            ref = planned   # reported only once published
            try:
                patch = export(wt, log, step, entry["head"], saved)
            except restart.Failed as exc:
                note = f"the patch was not exported: {exc}"
            sub = verify(wt, step, entry, saved, exclude)
            if sub:
                error = f"the submodule {sub} has uncommitted edits; nothing was deleted"
                return Discarded(False, patch, error, ref, note, found, superproject_only=True)
        for path in glob.glob(str(Path(wt) / CODEX_DIR)):
            shutil.rmtree(path, ignore_errors=True)
        if saved is not None:
            step.git(wt, "reset", "--hard", "--no-recurse-submodules", "HEAD")
            clean_untracked(wt, step, provisioned)
        entries = dirty(wt, step.raw, provisioned)
        if entries:
            return Discarded(False, patch, f"the worktree is still dirty after the reset: {entries[0]}", ref, note, found)
        if step.git(wt, "rev-parse", "HEAD") != entry["head"]:
            return Discarded(False, patch, "HEAD moved during the discard", ref, note, found)
    except GitProbeFailed as exc:
        return Discarded(False, error=f"the git operation state could not be read ({exc}); nothing was deleted")
    except restart.TrackedProvisioned as exc:
        return Discarded(False, error=f"{exc}; nothing was deleted", edits=True)
    except restart.Failed as exc:
        return Discarded(False, patch, str(exc), ref, note, found)
    return Discarded(True, patch, "", ref, note, found)
