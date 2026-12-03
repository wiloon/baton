"""Discard the uncommitted part of an interrupted run (#435, ADR 0015).

Keep every commit, save the uncommitted diff (tracked and untracked files, not ignored ones) as a
patch next to the run's log for the record, then reset the worktree to HEAD. The runner never
commits for an agent: a half-done edit is unverified, and no later run is given the patch.
"""

from dataclasses import dataclass
import glob
import json
import os
from pathlib import Path
import shutil

from . import session

CODEX_DIR = ".baton-codex-*"


class Handoff(Exception):
    """The interruption recovery ends with a handoff to the owner (the message is its text)."""


class Interruptions:
    """The recovery record of one item (#435): the runs that ended without a result line (or
    deferred a redo) with their saved patches. It survives a deferral, so the next tick goes
    straight to the redo, and is cleared when the step ends with a result or hands off."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            runs = json.loads(self.path.read_text())
        except (OSError, ValueError):
            runs = []
        self.runs = runs if isinstance(runs, list) else []
        self.ended = []

    def save(self):
        partial = self.path.with_name(self.path.name + ".tmp")
        partial.write_text(json.dumps(self.runs))
        os.replace(partial, self.path)   # atomic: a stop between two runs never leaves half a record

    def clear(self):
        self.runs = []
        self.path.unlink(missing_ok=True)

    def end(self):
        """The step ended with a result line: the recovery is over. The file goes; the runs stay readable
        on this object (their logs and patches) for a handoff that follows."""
        self.ended, runs = list(self.runs), self.runs
        self.clear()
        return runs

    def vendors(self):
        return tuple(dict.fromkeys(run["vendor"] for run in self.runs if run.get("kind") == "interrupted"))

    def terminal(self):
        """The recovery already ended in a handoff: no vendor is picked for it again."""
        return any(run.get("final") for run in self.runs)

    def pending(self):
        """A run recorded before its edits were discarded: a stop left its uncommitted part in the tree."""
        return next((run for run in self.runs if not run.get("discarded", True)), None)

    def authors(self):
        """The vendors whose retained commits were recorded while the recovery went on."""
        return tuple(dict.fromkeys(name for run in self.runs for name in run.get("authors", ())))

    def add(self, kind, vendor, model, log, patch, final=False, **more):
        run = {"kind": kind, "vendor": vendor, "model": model, "log": log, "patch": patch, "final": final, **more}
        self.runs.append(run)
        self.save()
        return run

    def update(self, run, **fields):
        run.update(fields)
        self.save()

    def describe(self):
        lines = []
        for run in self.runs:
            ended = ("was interrupted without a result line" if run["kind"] == "interrupted"
                     else "was deferred after editing")
            saved = f"its uncommitted edits are saved in {run['patch']}" if run["patch"] else "no uncommitted edits"
            lines.append(f"- {run['vendor']} ({run['model']}) {ended} (log {run['log']}): {saved}")
        return "\n".join(lines)


@dataclass
class Discarded:
    ok: bool
    patch: str = ""      # the saved patch, "" when there were no uncommitted edits
    error: str = ""      # the failed operation and its error, when not ok


def _git(wt, *args, env=None):
    kwargs = {"env": {**session.resolve().tools, **env}} if env else {}
    return session.run_process(["git", "-C", str(wt), *args], capture_output=True, **kwargs)


def _failed(done, what):
    return f"{what}: {done.stderr.decode(errors='replace').strip() or f'exit {done.returncode}'}"


def _dirty(wt):
    """The porcelain lines of uncommitted edits, less the Codex artifact directory; None when git failed."""
    done = _git(wt, "status", "--porcelain", "-z", "--untracked-files=all")
    if done.returncode:
        return None, _failed(done, "git status")
    entries = [e for e in done.stdout.decode(errors="replace").split("\0") if e]
    return [e for e in entries if not e[3:].startswith(".baton-codex-")], ""


def patch_path(log):
    log = Path(log)
    return log.with_name(log.stem + ".uncommitted.patch")


def discard(wt, log):
    """Archive, reset and verify WT. LOG is the interrupted run's log: the patch lands beside it."""
    head = _git(wt, "rev-parse", "HEAD")
    if head.returncode:
        return Discarded(False, error=_failed(head, "git rev-parse HEAD"))
    entries, error = _dirty(wt)
    if entries is None:
        return Discarded(False, error=error)
    patch = ""
    if entries:
        target = patch_path(log)
        index = target.with_name(target.name + ".index")
        scratch = {"GIT_INDEX_FILE": str(index)}
        try:
            for args, what in ((("read-tree", "HEAD"), "git read-tree"),
                               (("add", "-A", "--", ".", f":(exclude){CODEX_DIR}"), "git add")):
                done = _git(wt, *args, env=scratch)
                if done.returncode:
                    return Discarded(False, error=_failed(done, what))
            diff = _git(wt, "diff", "--cached", "--binary", "HEAD", env=scratch)
            if diff.returncode:
                return Discarded(False, error=_failed(diff, "git diff"))
            # A change staged and then undone in the working copy is only in the real index.
            staged = _git(wt, "diff", "--cached", "--binary", "HEAD")
            if staged.returncode:
                return Discarded(False, error=_failed(staged, "git diff --cached"))
            content = diff.stdout
            if staged.stdout:
                content = b"# staged changes\n" + staged.stdout + b"\n# working tree changes\n" + diff.stdout
            if not content.strip():
                return Discarded(False, error="git diff produced an empty patch for uncommitted edits")
            try:
                target.write_bytes(content)
            except OSError as exc:
                return Discarded(False, error=f"writing {target}: {exc}")
            if not target.is_file() or not target.stat().st_size:
                return Discarded(False, error=f"{target} is empty")
            patch = str(target)
        finally:
            index.unlink(missing_ok=True)
    for path in glob.glob(str(Path(wt) / CODEX_DIR)):
        shutil.rmtree(path, ignore_errors=True)
    for args in (("reset", "--hard", "HEAD"), ("clean", "-fd")):
        done = _git(wt, *args)
        if done.returncode:
            return Discarded(False, patch, _failed(done, f"git {' '.join(args)}"))
    entries, error = _dirty(wt)
    if entries is None:
        return Discarded(False, patch, error)
    if entries:
        return Discarded(False, patch, f"the worktree is still dirty after the reset: {entries[0]}")
    now = _git(wt, "rev-parse", "HEAD")
    if now.returncode or now.stdout != head.stdout:
        return Discarded(False, patch, "HEAD moved during the discard")
    return Discarded(True, patch)
