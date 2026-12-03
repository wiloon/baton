"""Discard the uncommitted part of an interrupted run (#435, ADR 0015).

Keep every commit, save the uncommitted edits (tracked and untracked files, not ignored ones) in a
Git backup under refs/baton/backup/issue-N/ (ADR 0023), export it as a patch next to the run's
log, then reset the worktree to HEAD, but only while the worktree still equals the backup. The
runner never commits for an agent: a half-done edit is unverified, and no later run is given the
patch. Every git command and record write goes through the `Step` (#487).
"""

from dataclasses import dataclass
import glob
from pathlib import Path
import shutil

from . import restart, session

CODEX_DIR = ".baton-codex-*"


@dataclass
class Discarded:
    ok: bool
    patch: str = ""      # the saved patch, "" when there were no uncommitted edits
    error: str = ""      # the failed operation and its error, when not ok
    backup: str = ""     # the backup ref, "" when there were no uncommitted edits
    note: str = ""       # a non-fatal problem (the patch export failed)


def _failed(done, what):
    return f"{what}: {done.stderr.decode(errors='replace').strip() or f'exit {done.returncode}'}"


def _plain(wt, *args, **env):
    done = session.run_process(["git", "-C", str(wt), *args], capture_output=True)
    if done.returncode:
        raise restart.Failed(_failed(done, f"git {args[0]}"))
    return done.stdout


def dirty(wt, raw=_plain):
    """The porcelain lines of uncommitted edits, less the Codex artifact directory. Raises
    restart.Failed. RAW(wt, *args) runs git (a Step's, inside a discard)."""
    out = raw(wt, "status", "--porcelain", "-z", "--untracked-files=all")
    entries = [e for e in out.decode(errors="replace").split("\0") if e]
    return [e for e in entries if not e[3:].startswith(".baton-codex-")]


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


def verify(wt, step, entry, saved):
    """Raise Failed unless the worktree still equals the backup and the entry's branch and HEAD."""
    if (step.git(wt, "branch", "--show-current") != entry["branch"]
            or step.git(wt, "rev-parse", "HEAD") != entry["head"]):
        raise restart.Failed("the branch or HEAD changed after the backup; nothing was deleted")
    if (step.git(wt, "write-tree") != saved.staged
            or restart.scratch_tree(wt, step.git, (CODEX_DIR,)) != saved.full):
        raise restart.Failed("the worktree changed after the backup; nothing was deleted")


def discard(wt, log, step):
    """Back up, reset and verify WT, the in-progress entry of STEP being its intent. LOG is the
    interrupted run's log: the patch lands beside it. Failed errors become a not-ok result."""
    saved, ref, patch, note = None, "", "", ""
    try:
        entry = step.entry
        saved = restart.snapshot(wt, entry["head"], step.git, (CODEX_DIR,))
        if saved is None:
            step.note(clean=True)
        else:
            ref = restart.backup_ref(step.issue, saved.second)
            step.note(ref=ref, staged=saved.staged, full=saved.full, first=saved.first, second=saved.second)
            step.git(wt, "update-ref", ref, saved.second)
            try:
                patch = export(wt, log, step, entry["head"], saved)
            except restart.Failed as exc:
                note = f"the patch was not exported: {exc}"
            verify(wt, step, entry, saved)
        for path in glob.glob(str(Path(wt) / CODEX_DIR)):
            shutil.rmtree(path, ignore_errors=True)
        if saved is not None:
            for args in (("reset", "--hard", "HEAD"), ("clean", "-fd")):
                step.git(wt, *args)
        entries = dirty(wt, step.raw)
        if entries:
            return Discarded(False, patch, f"the worktree is still dirty after the reset: {entries[0]}", ref, note)
        if step.git(wt, "rev-parse", "HEAD") != entry["head"]:
            return Discarded(False, patch, "HEAD moved during the discard", ref, note)
    except restart.Failed as exc:
        return Discarded(False, patch, str(exc), ref, note)
    return Discarded(True, patch, "", ref, note)
