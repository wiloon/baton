"""Recovery steps with a journalled intent and outcome (#487, ADR 0022, ADR 0023).

The record of an issue's interrupted dev runs lives in one JSON list, `dev-interrupted-{issue}.json`,
replaced whole with `statefile.replace`. A step writes an in-progress entry before its first side
effect (`Step.begin`) and replaces it with the finished entry in one write (`Step.finish`). Every
state write and every git command of the step goes through `Step`, which counts them and calls
`FAULT(index, label)` first: tests raise from it to stop the runner at exactly that point.

A record that shows an unfinished step is never resumed: the next tick hands off with the evidence.
"""
import json
from pathlib import Path
from subprocess import SubprocessError

from . import restart, session, statefile
from .common import child_env

FAULT = None   # tests: a callable(index, label) run before every state write and git command


class Handoff(Exception):
    """The interruption recovery ends with a handoff to the owner (the message is its text)."""


class Interruptions:
    """The recovery record of one issue (#435): the runs that ended without a result line (or
    deferred a redo) with their saved patches and backups. It survives a deferral, so the next tick
    goes straight to the redo, and is cleared when the step ends with a result or hands off.
    An unreadable or invalid file raises Handoff: it is never read as empty."""

    def __init__(self, path):
        self.path = Path(path)
        self.runs = []
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:   # ValueError: the bytes are not UTF-8
            raise Handoff(f"The interruption record {self.path} is unreadable: {exc}") from exc
        try:
            runs = json.loads(text)
        except ValueError as exc:
            raise Handoff(f"The interruption record {self.path} is unreadable: {exc}") from exc
        if not (isinstance(runs, list) and all(self.well_formed(run) for run in runs)):
            raise Handoff(f"The interruption record {self.path} is unreadable: not a list of runs")
        self.runs = runs

    @staticmethod
    def well_formed(run):
        """A finished run (also the legacy shape, without `state`), an in-progress one or an open launch."""
        if isinstance(run, dict) and run.get("kind") == "launch":
            return all(isinstance(run.get(key), str) and "\0" not in run[key]
                       for key in ("role", "vendor", "tag", "started", "worktree", "branch", "head"))
        if not isinstance(run, dict) or not all(isinstance(run.get(key), str) for key in ("kind", "vendor", "log")):
            return False
        if run["kind"] not in ("interrupted", "deferred"):
            return False
        if any(key in run and not isinstance(run[key], str) for key in ("model", "patch", "backup", "ref", "worktree",
                                                                          "branch", "head", "staged", "full", "first", "second", "note")):
            return False
        if any(key in run and not isinstance(run[key], bool) for key in ("final", "clean", "edits", "superproject_only")):
            return False
        if any("\0" in value for value in run.values() if isinstance(value, str)):
            return False
        if "state" not in run:
            return True
        return run["state"] == "in-progress" and all(isinstance(run.get(key), str) for key in ("worktree", "branch", "head"))

    def save(self):
        statefile.replace(self.path, json.dumps(self.runs))

    def clear(self):
        self.runs = []
        self.path.unlink(missing_ok=True)

    def launches(self):
        """The launches that did not close (#490): at most one is ever written."""
        return [run for run in self.runs if run.get("kind") == "launch"]

    def vendors(self):
        return tuple(dict.fromkeys(run["vendor"] for run in self.runs if run.get("kind") == "interrupted"))

    def terminal(self):
        """The recovery already ended in a handoff: no vendor is picked for it again."""
        return any(run.get("final") for run in self.runs)

    def unfinished(self):
        """The runs whose discard began and did not finish."""
        return [run for run in self.runs if run.get("state") == "in-progress"]

    def describe_launches(self):
        """Only the open launches' recorded evidence: an earlier run's log never stands for them."""
        return self.describe(only="launch")

    def describe(self, probe=None, only=None):
        """One line per run. PROBE(run) names what the runner can confirm of an unfinished one."""
        lines = []
        for run in self.runs:
            if only and run["kind"] != only:
                continue
            if run["kind"] == "launch":
                lines.append(f"- {run['vendor']} launch '{run['role']}' (run tag {run['tag']}, started {run['started']}) "
                             f"did not close; worktree {run['worktree']}, branch {run['branch'] or 'unknown'}, "
                             f"start HEAD {run['head'] or 'unknown'}")
                continue
            if run.get("state") == "in-progress":
                try:
                    evidence = probe(run) if probe else "state unknown"
                except (OSError, ValueError, SubprocessError, restart.Failed) as exc:
                    raise Handoff(f"The interruption record {self.path} is unreadable: {exc}") from exc
                lines.append(f"- {run['vendor']} ({run.get('model', 'unknown')}) was interrupted and its discard "
                             f"did not finish (log {run['log']}): {evidence}")
                continue
            ended = ("was interrupted without a result line" if run["kind"] == "interrupted"
                     else "was deferred after editing")
            if run.get("superproject_only"):
                saved = "the backup covers the superproject only; submodule edits were not saved"
                if run.get("patch"):
                    saved += f"; the superproject patch is in {run['patch']}"
            elif run.get("patch"):
                saved = f"its uncommitted edits are saved in {run['patch']}"
            elif run.get("backup"):
                saved = "its uncommitted edits are saved in the backup (no patch was exported)"
            elif run.get("edits"):
                saved = "it had uncommitted edits and no backup was confirmed"
            else:
                saved = "no uncommitted edits"
            if run.get("backup"):
                saved += f" (backup {run['backup']})"
            if run.get("note"):   # the export error, or why the discard failed
                saved += f"; {run['note']}"
            lines.append(f"- {run['vendor']} ({run.get('model', 'unknown')}) {ended} (log {run['log']}): {saved}")
        return "\n".join(lines)


class Step:
    """The one entry of a recovery step's side effects: git commands and record writes."""

    count = 0   # calls so far, across all steps of the process (tests read it)

    def __init__(self, record, issue, wt):
        self.record, self.issue, self.wt = record, issue, str(wt)
        self.open = False

    @staticmethod
    def enter(label):
        Step.count += 1
        if FAULT:
            FAULT(Step.count, label)

    def raw(self, cwd, *args, **env):
        """Run git in CWD; its stdout bytes. Failed with the command's error."""
        self.enter(f"git {args[0]}")
        done = session.run_process(["git", "-C", str(cwd), *args], capture_output=True,
                                   env=child_env(**restart.IDENTITY, **env))
        if done.returncode:
            raise restart.Failed(f"git {args[0]}: {done.stderr.decode(errors='replace').strip() or f'exit {done.returncode}'}")
        return done.stdout

    def git(self, cwd, *args, **env):
        return self.raw(cwd, *args, **env).decode(errors="replace").strip()

    def write(self, label):
        self.enter(f"write {label}")
        try:
            self.record.save()
        except OSError as exc:
            raise restart.Failed(f"writing {self.record.path}: {exc}") from exc

    def begin(self, kind, vendor, model, log, final):
        """The intent: written before the first side effect."""
        entry = {"kind": kind, "vendor": vendor, "model": model, "log": log, "final": final,
                 "state": "in-progress", "worktree": self.wt,
                 "branch": self.git(self.wt, "branch", "--show-current"), "head": self.git(self.wt, "rev-parse", "HEAD")}
        before = self.record.runs
        # The write that takes a step over closes an open launch: it replaces the launch entry (#490).
        self.record.runs = [run for run in before if run.get("kind") != "launch"] + [entry]
        self.open = True
        try:
            self.write("begin")
        except restart.Failed:
            self.record.runs = before   # a launch entry stays open
            self.open = False
            raise
        return entry

    def launch(self, role, vendor, tag, started, branch, head):
        """The launch entry, in one write before the dispatch; it replaces the open one of an earlier launch."""
        entry = {"kind": "launch", "role": role, "vendor": vendor, "tag": tag, "started": started,
                 "worktree": self.wt, "branch": branch, "head": head}
        before = self.record.runs
        self.record.runs = [run for run in before if run.get("kind") != "launch"] + [entry]
        try:
            self.write("launch")
        except restart.Failed:
            self.record.runs = before
            raise

    def close_launch(self):
        """Remove the open launch entry in one write (a first run that deferred spent no interruption)."""
        before = self.record.runs
        self.record.runs = [run for run in before if run.get("kind") != "launch"]
        if self.record.runs:
            try:
                self.write("close launch")
            except restart.Failed:
                self.record.runs = before
                raise
            return
        self.enter("write close launch")
        try:
            self.record.path.unlink(missing_ok=True)
        except OSError as exc:
            self.record.runs = before
            raise restart.Failed(f"removing {self.record.path}: {exc}") from exc

    @property
    def entry(self):
        return self.record.runs[-1]

    def note(self, **fields):
        """Add facts to the in-progress entry (the backup's name and trees, a clean status)."""
        self.entry.update(fields)
        self.write("note")

    def finish(self, kind, vendor, model, log, patch, final, backup="", edits=False, *, superproject_only=False,
               note=""):
        """The outcome: the finished entry replaces the in-progress one in one write."""
        done = {"kind": kind, "vendor": vendor, "model": model, "log": log, "patch": patch,
                "final": final, "backup": backup, "edits": edits}
        if note:
            done["note"] = note
        if superproject_only:
            done["superproject_only"] = True
        if self.open:
            self.record.runs[-1] = done
        else:
            self.record.runs.append(done)
        self.write("finish")
        self.open = False
