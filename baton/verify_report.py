"""The failure report for a failed verification (#590).

`verify.sh` prints status lines and the last 200 lines of the log; for a Playwright run that tail
is mostly web-server output. `augment` reads the full log and the attempt's artifacts directory
from the status lines, puts a short report of what failed between the status lines and the tail,
and leaves a searchable copy of the log (and the small `error-context.md` files) in the context
directory, where every fixer can already read and search.
"""

import json
import re
import shutil
from pathlib import Path

TAIL_MARKER = "Last 200 lines:"
REPORT_CAP = 6000          # characters, so the status lines and the report fit well inside the prompt cap
LOG_COPY_CAP = 5 * 1024 * 1024
ARTIFACT_COPY_CAP = 64 * 1024
ENTRY_LINES = 14
MAX_ENTRIES = 8

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_LOG_PATH = re.compile(r"full log: (.+?)\)\.?$", re.M)
_ARTIFACTS = re.compile(r"^Test output kept in (.+)$", re.M)
_PLAYWRIGHT = re.compile(r"^\s*\d+\) \[[^\]]*\] › .+$")
_PLAYWRIGHT_END = re.compile(r"^\s*(\d+ (failed|passed|flaky|skipped|did not run)\b|Error Context:|Serving HTML report)")
_JEST_BLOCK = re.compile(r"^\s*● (?!Console\b).+$")
_JEST_SUITE = re.compile(r"^\s*FAIL\s+\S+")
_GO_FAIL = re.compile(r"^\s*--- FAIL: .+$")
MAX_MARKERS = 12           # marker lines kept in the fallback report, each with its context
CONTEXT_BEFORE = 1
CONTEXT_AFTER = 3          # jscpd lists a clone's two locations right after its `[NEW]` line
_ERROR_LINE = re.compile(r"error[ :\[(]|error TS\d+|\bFAILED\b|✖|Traceback|^E {2,}|SyntaxError|\bpanic:|\[NEW\]|\bexit(?:ed with| code| status)(?: code| status)? [1-9]", re.I)


# Structured test evidence (#662). A host hook that can prove individual test executions writes one
# `BATON-TEST {json}` line per test to the file named by $VERIFY_RESULTS, which the runner created
# and reads: suite, project, file (repository-relative), title, status (passed, failed or skipped)
# and, for a failure, error {type, message, site}. The verify hook also writes `BATON-CHECKS complete`
# there once every ordinary check ran to its end and its only failures are the BATON-TEST failed
# lines. The verify log is never evidence: branch-controlled checks print into it. The hook keeps
# the variable from the branch's own checks. The bounded text report below stays what fix prompts
# show; absence from a failure list, a skipped test, an exit code or that report never establishes a result.
TEST_LINE = re.compile(r"^BATON-TEST(?: (.*))?\r?$", re.M)
CHECKS_COMPLETE = re.compile(r"^BATON-CHECKS complete\s*$", re.M)
STATUSES = ("passed", "failed", "skipped")
INVALID = "invalid"


def checks_complete(text):
    """True when the results channel says every ordinary check ran."""
    return bool(CHECKS_COMPLETE.search(_ANSI.sub("", text)))


def redact(text, *roots):
    """TEXT without terminal formatting, absolute worktree prefixes and runs of whitespace."""
    text = _ANSI.sub("", str(text))
    for root in roots:
        text = text.replace(str(root).rstrip("/") + "/", "")
    return " ".join(text.split())


def _field(data, key, *roots):
    value = data.get(key) if isinstance(data, dict) else None
    return redact(value, *roots) if isinstance(value, str) else ""


def _relative(path):
    return bool(path) and not path.startswith(("/", "-")) and ".." not in path.split("/")


def valid_observation(identity, status, error):
    """Whether (IDENTITY, STATUS, ERROR) is valid evidence: a four-part identity with a relative file, a
    known status, and for a failure an error with a type, message and relative site."""
    ok = (isinstance(identity, (tuple, list)) and len(identity) == 4 and all(isinstance(p, str) and p for p in identity)
          and _relative(identity[2]) and status in STATUSES)
    if ok and status == "failed":
        ok = (isinstance(error, dict) and all(isinstance(error.get(k), str) and error[k] for k in ("type", "message", "site"))
              and _relative(error["site"]))
    return ok


def _records(text, roots):
    """Each BATON-TEST line of TEXT in order: its result, or None for a record that blocks a decision."""
    for raw in TEST_LINE.findall(_ANSI.sub("", text)):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        identity = tuple(_field(data, key, *roots) for key in ("suite", "project", "file", "title"))
        status = data.get("status") if isinstance(data, dict) else None
        error = None
        if status == "failed":
            given = data.get("error") if isinstance(data, dict) else None
            error = {key: _field(given, key, *roots) for key in ("type", "message", "site")}
        ok = valid_observation(identity, status, error)
        if ok:
            yield {"identity": identity, "status": status, "error": error}
        elif status != "passed" and status != "skipped":
            yield None


def parse_observations(text, *roots):
    """Every valid test record of TEXT in order, none collapsed: (observations, number of invalid records)."""
    records = list(_records(text, roots))
    return [r for r in records if r], records.count(None)


def parse_results(text, *roots):
    """The tests the results channel reports, the last report of an identity winning: {identity: result}.
    An identity is (suite, project, file, title) with a repository-relative file. A record that is
    not valid evidence (not JSON, a field missing or not a string, a failure without its error type,
    message or relative site, an unknown status) is kept as a result with status "invalid", so it
    can only block a decision."""
    observed, invalid = parse_observations(text, *roots)
    found = {r["identity"]: r for r in observed}
    for number in range(1, invalid + 1):
        identity = ("", "", "(unidentified)", f"record {number}")
        found[identity] = {"identity": identity, "status": INVALID, "error": None}
    return found


def log_copy_path(ctx, kind, number):
    return Path(ctx, f"{kind}-{number}-verify-log.txt")


def artifacts_copy_dir(ctx, kind, number):
    return Path(ctx, f"{kind}-{number}-verify-artifacts")


def clear(ctx, kind, number):
    """Remove the copies after a passing run."""
    log_copy_path(ctx, kind, number).unlink(missing_ok=True)
    shutil.rmtree(artifacts_copy_dir(ctx, kind, number), ignore_errors=True)


def _clean(lines):
    return [_ANSI.sub("", line).rstrip() for line in lines]


def _entry(lines, start, stop):
    """Up to ENTRY_LINES non-blank lines from START, ending before STOP(line); web-server lines left out."""
    out = []
    for line in lines[start:]:
        if out and stop(line):
            break
        if not line.strip() or line.lstrip().startswith("[WebServer]"):
            continue
        out.append(line.rstrip("─ ").rstrip() if not out else line.rstrip())
        if len(out) >= ENTRY_LINES:
            break
    return "\n".join(out)


def parse(text):
    """The failed tests of a Playwright, Jest or Go log, else the first error lines; [] if none."""
    lines = _clean(text.splitlines())
    entries, seen = [], set()

    def add(entry):
        key = entry.splitlines()[0].strip()
        if key not in seen and len(entries) < MAX_ENTRIES:
            seen.add(key)
            entries.append(entry)

    for i, line in enumerate(lines):
        if _PLAYWRIGHT.match(line):
            add(_entry(lines, i, lambda l: bool(_PLAYWRIGHT.match(l) or _PLAYWRIGHT_END.match(l))))
        elif _GO_FAIL.match(line):
            body = []
            for follow in lines[i + 1:]:
                if not follow[:1].isspace() or not follow.strip():
                    break
                body.append(follow)
            add("\n".join([line.strip(), *body[:ENTRY_LINES]]))
        elif _JEST_SUITE.match(line):
            add(line.strip())
        elif _JEST_BLOCK.match(line):
            add(_entry(lines, i, lambda l: bool(_JEST_BLOCK.match(l) or _JEST_SUITE.match(l))))
    if entries:
        return entries
    return [_markers(lines)] if any(_marker(line) for line in lines) else []


def _marker(line):
    return bool(_ERROR_LINE.search(line)) and not line.lstrip().startswith("[WebServer]")


def _markers(lines):
    """The lines that match a failure marker with a little context, in log order; skipped ranges are marked."""
    hits = [i for i, line in enumerate(lines) if _marker(line)]
    if len(hits) > MAX_MARKERS:   # keep the clones jscpd flags first, then the earliest of the rest
        hits = sorted(sorted(hits, key=lambda i: "[NEW]" not in lines[i])[:MAX_MARKERS])
    keep = set()
    for i in hits:
        keep.update(range(max(0, i - CONTEXT_BEFORE), min(len(lines), i + CONTEXT_AFTER + 1)))
    out, last = [], -1
    for i in sorted(keep):
        if not lines[i].strip() or lines[i].lstrip().startswith("[WebServer]"):
            continue
        if i - last > 1:
            skipped = i - last - 1
            if skipped:
                out.append(f"[… {skipped} lines omitted …]")
        out.append(lines[i].strip())
        last = i
    if last < len(lines) - 1 and out:
        out.append(f"[… {len(lines) - 1 - last} lines omitted …]")
    return "\n".join(out)


def _copy_log(log, dest):
    """Copy LOG to DEST, cut to its last LOG_COPY_CAP bytes; the line it starts with then says so."""
    size = log.stat().st_size
    with log.open("rb") as handle:
        head = b""
        if size > LOG_COPY_CAP:
            handle.seek(size - LOG_COPY_CAP)
            head = f"[... first {size - LOG_COPY_CAP} bytes cut; the full log is {log} ...]\n".encode()
        dest.write_bytes(head + handle.read())


def _artifacts(directory, copy_dir):
    """Report lines for the error-context and trace files under DIRECTORY; small error contexts are copied."""
    shutil.rmtree(copy_dir, ignore_errors=True)   # a copy of an earlier attempt must not outlive it
    if directory is None or not directory.is_dir():
        return ["Artifacts: none (the run left no test output)."]
    lines = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = path.name
        if name == "error-context.md":
            if path.stat().st_size <= ARTIFACT_COPY_CAP:
                target = copy_dir / path.relative_to(directory)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                lines.append(f"- error-context.md: {target}")
            else:
                lines.append(f"- error-context.md (over {ARTIFACT_COPY_CAP // 1024} KB, not copied; open it with Read): {path}")
        elif name.endswith(".trace") or (name.endswith(".zip") and "trace" in name):
            lines.append(f"- trace (open it with Read): {path}")
    return ["Artifacts:", *lines] if lines else [f"Artifacts: no error-context.md or trace files under {directory}."]


def augment(failure, ctx, kind, number):
    """FAILURE with the report between its status lines and the tail; FAILURE as is when it has no log path."""
    match = _LOG_PATH.search(failure)
    if not match:
        return failure
    log = Path(match.group(1))
    kept = _ARTIFACTS.search(failure)
    copy = log_copy_path(ctx, kind, number)
    copy.unlink(missing_ok=True)
    try:
        _copy_log(log, copy)
        copy_line = f"Searchable copy of the full log: {copy} (search it with rg or grep for anything not shown here)."
    except OSError as error:
        copy_line = f"The log could not be copied to the context directory ({error}); the full log is {log}."
    try:
        entries = parse(log.read_text(errors="replace"))
    except Exception as error:   # a parser bug must not stop the repair run
        entries = None
        notice = f"Failure report unavailable: the report parser failed ({type(error).__name__})."
    else:
        notice = "Failure report: no failed test or error line was recognised in the log."
    try:
        artifacts = _artifacts(Path(kept.group(1)) if kept else None, artifacts_copy_dir(ctx, kind, number))
    except Exception as error:
        artifacts = [f"Artifacts: could not be listed ({type(error).__name__})."]
    if entries:
        report = "\n".join(["Failure report (from the full log):", copy_line, *entries, *artifacts])
    else:
        report = "\n".join([notice, copy_line, *artifacts])
    if len(report) > REPORT_CAP:
        report = report[:REPORT_CAP].rstrip() + "\n[... report cut ...]"
    index = failure.find(TAIL_MARKER)
    if index < 0:
        return failure + "\n" + report
    return failure[:index] + report + "\n" + failure[index:]
