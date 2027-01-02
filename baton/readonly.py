"""A read-only run must leave its worktree as it found it (#669, #711).

`take` records the worktree before the run: branch, HEAD, the git operation in progress, the index
and every path `git status` lists, with its content digest. `finish` compares after the run. An
unchanged run passes however dirty the worktree already was, and nothing is reset. A changed run
fails with the paths it touched and the worktree is put back at the starting commit.

Both production entry points use this module: `dispatch._dispatch` and `python -m baton.agents run`.
No adapter or caller checks or resets the worktree of a read-only run itself.
"""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

from . import common
from .common import GitProbeFailed, git_operations, restore_run

SHOWN = 20
LOG_INSIDE = "RESULT: failed the log of a read-only run must be outside the worktree"
LEFT = "; the worktree was left as it is"
RESET = "; the worktree was reset to the starting commit and cleaned"
DIRT_REMOVED = ", removing changes present before the run"
SHOT_WRITERS = ("dev",)   # the roles whose run writes into shots_dir; any other run only reads it


@dataclass(frozen=True)
class Baseline:
    ref: str            # refs/heads/<branch>, or HEAD when detached
    head: str
    operations: tuple   # common.OPERATION_STATE names in progress
    index: frozenset    # `git ls-files --stage` entries
    status: dict        # path -> the XY code `git status --porcelain` gives it
    files: dict         # path -> content digest of each status path; "" when it does not exist
    skip: tuple         # repository-relative paths the run may write


def covers(req):
    """True for a run this module guards: every read-only run, and every spec review."""
    return req.readonly or req.role == "spec_review"


def writable(req, *more):
    """The paths REQ's run is allowed to write: its artifacts, never a path it only reads."""
    shots = req.shots_dir if req.role in SHOT_WRITERS else ""
    return tuple(path for path in (req.output, shots, *more) if path)


def refusal(req):
    """Why REQ must not launch, or "". The runner and the adapter write the run log and its
    sidecars; inside the worktree they would read as the agent's changes."""
    if _inside(req.cwd, req.log) is not None:
        return LOG_INSIDE
    return ""


def before_failure(probe):
    return f"RESULT: failed git state probe failed before a read-only run: {probe}"


def _inside(cwd, path):
    """PATH relative to CWD when it lies inside it (or is it), else None."""
    try:
        return Path(os.path.realpath(path)).relative_to(os.path.realpath(cwd)).as_posix()
    except ValueError:
        return None


def _probe(cwd, *args):
    out = common.git(cwd, *args)
    if out is None:
        raise GitProbeFailed(f"git {' '.join(args)}: failed")
    return out


def _status(cwd):
    """path -> XY for every entry of `git status --porcelain=v1 -z --untracked-files=all`."""
    fields = _probe(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    found, i = {}, 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        found[path] = code
        if "R" in code or "C" in code:   # the next field is the path it was renamed or copied from
            if i < len(fields) and fields[i]:
                found[fields[i]] = code
            i += 1
    return found


def _digest(cwd, path):
    """A digest of PATH's content (a symlink's target); "" when it does not exist."""
    return file_state(cwd, path)[1]


def file_state(cwd, path):
    """Return PATH's filesystem mode and content digest, or (None, "") if absent.
    Reject unsupported file types before opening them."""
    full = Path(cwd, path)
    try:
        st = os.lstat(full)
        if stat.S_ISLNK(st.st_mode):
            return st.st_mode, "link:" + hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
        if stat.S_ISDIR(st.st_mode):
            return st.st_mode, "dir"
        if not stat.S_ISREG(st.st_mode):
            raise GitProbeFailed(f"unsupported file type: {path}")
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise GitProbeFailed(f"unsupported file type: {path}")
            digest = hashlib.sha256()
            while chunk := os.read(fd, 65536):
                digest.update(chunk)
            return mode, "file:" + digest.hexdigest()
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        raise GitProbeFailed(f"read {path}: {exc.strerror or exc}") from exc


def _skipped(path, skip):
    return any(path == entry or path.startswith(f"{entry}/") for entry in skip)


def take(cwd, allowed=()):
    """The worktree's state before a read-only run. ALLOWED: the paths the run may write (its
    artifacts); those inside CWD are left out. Raises GitProbeFailed when any probe fails."""
    skip = tuple(rel for rel in (_inside(cwd, path) for path in allowed if path) if rel and rel != ".")
    ref = _probe(cwd, "rev-parse", "--symbolic-full-name", "HEAD")
    head = _probe(cwd, "rev-parse", "HEAD")
    operations = tuple(git_operations(cwd))
    index = frozenset(entry for entry in _probe(cwd, "ls-files", "--stage", "-z").split("\0") if entry)
    status = {path: code for path, code in _status(cwd).items() if not _skipped(path.rstrip("/"), skip)}
    files = {path: _digest(cwd, path) for path in status}
    return Baseline(ref, head, operations, index, status, files, skip)


def changes(cwd, base):
    """What a run changed since BASE, as the text the failure names; "" when nothing changed.
    Raises GitProbeFailed when a probe fails."""
    now = take(cwd, [str(Path(cwd, entry)) for entry in base.skip])
    if now.ref != base.ref:
        return "branch switched"
    if now.head != base.head:
        return "HEAD moved"
    if left := [name for name in now.operations if name not in base.operations]:
        return f"git operation left in progress: {', '.join(left)}"
    paths = {path for path in set(base.status) | set(now.status) if base.status.get(path) != now.status.get(path)}
    paths |= {path for path, digest in base.files.items() if _digest(cwd, path) != digest}
    paths |= {entry.partition("\t")[2] for entry in base.index ^ now.index}
    if not paths and now.operations != base.operations:
        return "git operation state changed"
    listed = sorted(paths)
    more = f" and {len(listed) - SHOWN} more" if len(listed) > SHOWN else ""
    return ", ".join(listed[:SHOWN]) + more


def changed_outcome(display, role, detail):
    return f"RESULT: failed {display} changed files in a read-only {role.replace('_', ' ')}: {detail}"


def left_outcome(cwd, base, display, role):
    """For a run that ended in an exception: ("failure", outcome) naming what it changed, with the
    worktree left as it is; ("restore_failed", check) when it cannot be read; ("", "") when unchanged."""
    try:
        detail = changes(cwd, base)
    except GitProbeFailed as exc:
        return "restore_failed", str(exc)
    return ("failure", changed_outcome(display, role, detail) + LEFT) if detail else ("", "")


def finish(cwd, base, display, role):
    """After a run that completed. ("", "") when it changed nothing: the worktree stays as it is.
    ("failure", outcome) when it changed the worktree and the worktree was put back at the starting
    commit. ("restore_failed", check) when the state cannot be read, the restore cannot be verified,
    or the run started inside a git operation, which is its caller's to end: nothing is reset then."""
    try:
        detail = changes(cwd, base)
    except GitProbeFailed as exc:
        return "restore_failed", str(exc)
    if not detail:
        return "", ""
    if base.operations:
        return "restore_failed", ("a read-only run that started inside a git operation changed the worktree: "
                                  + ", ".join(base.operations))
    if check := restore_run(cwd, base.ref, base.head):
        return "restore_failed", check
    return "failure", changed_outcome(display, role, detail) + RESET + (DIRT_REMOVED if base.status else "")
