"""Each watched repository's nightly hook on its origin/main: python -m baton.nightly.

For checks CI doesn't run (such as a Playwright suite), so a merged change is run again every
night. The hook gets a fresh worktree with the repository's env files; exit 0 is green and its
last output line is the summary. Every nightly holds its repository's nightly.lock for the whole run
and takes no other repository's lock (ADR 0029). By default (nightly_exclusive) it also takes its own
repository's lock, because such checks may bind fixed ports, so it excludes only that repository's
ticks; with nightly_exclusive = false it runs alongside them. A held lock wins: the night is skipped
(75). Anything but green reaches the owner.
"""
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid

from . import baseline, git_retry, maintenance
from .dev import copy_env_files

WORKTREE = "nightly"
BUSY = 75
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _git(repo, *args, env=None):
    # Through git_retry: a tick of the same repository may hold a Git lock file in this clone (ADR 0029).
    return git_retry.run(["git", "-C", str(repo), *args], runner=subprocess.run, capture_output=True, text=True, env=env)


def _remove(repo, wt, env):
    _git(repo, "worktree", "remove", "--force", str(wt), env=env)
    _git(repo, "worktree", "prune", env=env)


def summary(output):
    """The hook's last nonempty line."""
    lines = [line.strip() for line in ANSI.sub("", output).replace("\r", "").splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def _head(wt, tools):
    """The worktree's HEAD, or None when Git cannot say."""
    done = _git(wt, "rev-parse", "HEAD", env=tools)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _record(repo_state, wt, before, rc, results, tools, log):
    """Replace the repository's latest structured result with this completed run's (ADR 0041). BEFORE
    is the HEAD captured before the hook ran: when the hook moved HEAD, or HEAD is unknown, the
    results prove nothing about one commit and are recorded as no evidence. Nothing here fails the night."""
    try:
        try:
            text = results.read_text(errors="replace") if results.is_file() else ""
        except OSError as error:
            log(f"nightly: could not read the structured result: {error}")
            text = ""
        if not _discard(results):
            log("nightly: could not discard the structured result; recording no evidence")
            text = ""
        after = _head(wt, tools)
        if before is None or after != before:
            log(f"nightly: HEAD moved during the hook ({before} -> {after}); recording no evidence")
            text = ""
        baseline.write_nightly(repo_state, baseline.nightly_record(before or "", time.time(), rc, text, wt))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        log(f"nightly: could not record the structured result: {error}")


def _discard(path):
    """Remove the results path the hook may have left (a file or a directory); False when it could not be."""
    try:
        shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def run(*, state, gh_repo, repo_state, exclusive=True, logs, wt_root, repo, env_files, hook, tools, notify, log):
    if hook is None:
        log("nightly: no nightly hook configured; nothing to run")
        return 0
    admitted = maintenance.admit_nightly(state, gh_repo, exclusive)
    if admitted.reason is not None:
        log(f"nightly: maintenance ({admitted.reason})")
        return 0
    if admitted.lock is None:
        log(f"nightly: {admitted.busy} busy; skipped tonight")
        return BUSY
    with admitted.lock:
        wt = Path(wt_root, WORKTREE)
        _remove(repo, wt, tools)
        fetched = _git(repo, "fetch", "-q", "--prune", "origin", env=tools)
        added = _git(repo, "worktree", "add", "-q", "--detach", str(wt), "origin/main", env=tools)
        if fetched.returncode or added.returncode:
            log("nightly: could not set up the worktree")
            notify("nightly could not start", (fetched.stderr + added.stderr)[-500:])
            return 1
        try:
            copy_env_files(wt, env_files)
            file = Path(logs, f"{time.strftime('%F-%H%M%S')}-nightly.log")
            started = time.monotonic()
            results = Path(logs, f"{file.stem}-{uuid.uuid4().hex}.results")   # fresh per run: the structured evidence the hook may write (ADR 0041)
            before = _head(wt, tools)
            with file.open("w") as out:
                rc = subprocess.run([str(hook), str(wt)], stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    env={**(os.environ if tools is None else tools), "VERIFY_RESULTS": str(results)}).returncode
            _record(repo_state, wt, before, rc, results, tools, log)
            result = summary(file.read_text(errors="replace"))
            log(f"nightly rc={rc} {result} duration={int(time.monotonic() - started)}s log={file}")
            if rc == 0:
                return 0
            head = _git(repo, "rev-parse", "--short", "origin/main", env=tools).stdout.strip()
            notify("nightly is not green", f"main at {head}: {result}. Log on {socket.gethostname()}: {file}")
            return 1
        finally:
            _remove(repo, wt, tools)


def main(argv=None):
    """Every configured repository's nightly hook, one after another: 1 if any night is not green,
    else 75 if any was skipped as busy."""
    import argparse
    from . import notify, session
    from .config import default_config_path, load
    from .initialization import prepare
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=default_config_path())
    config = load(parser.parse_args(argv).config)
    prepare(config)
    results = []
    for repo in config.repos:
        env = session.create(config, repo=repo)
        token = session.bind(env)
        try:
            results.append(run(state=config.paths.state, gh_repo=repo.gh_repo, repo_state=env.dirs.state, exclusive=repo.nightly_exclusive,
                               logs=env.dirs.logs, wt_root=env.dirs.worktrees, repo=env.dirs.clone,
                               env_files=repo.env_files, hook=repo.nightly_hook, tools=env.tools,
                               notify=notify.notify, log=notify.log))
        finally:
            session._active.reset(token)
    return 1 if 1 in results else BUSY if BUSY in results else 0


if __name__ == "__main__":
    sys.exit(main())
