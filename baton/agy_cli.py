"""Antigravity CLI (`agy`), Gemini models only (#109).

agy also serves Claude and GPT-OSS models; a Claude model run through it would review
Claude's own work while counting as another vendor, so `valid_model` admits `gemini-*` only
and every run proves the model it used (ADR 0004). The CLI never fails a run that was denied
a tool: it exits 0 with an empty response, so denied actions, an empty response and bad model
evidence all make a failed run here, and a failed write run is reset to its start commit.
Like Grok it gets no GitHub access: the runner pushes and posts for it.
"""
import json
import math
import os
import re
import shlex
import stat
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from .common import (CANNOT_START, Run, child_env, events, git, has_result_line, log_objects, outcome_line, read,
                     resumable, run_cli, screenshot_project, usage_total)

ID = "agy"
DISPLAY_NAME = "Antigravity"
ANALYST_ALIAS = "agy_analyst"
# Not retrospective-capable (SUPPORTED_ROLES): the analyst constants only keep registry iteration total.
ANALYST_FAMILY = r"(?!)"
ANALYST_REQUEST_FAMILY = ANALYST_FAMILY
ANALYST_MIXED_MODELS = False
ANALYST_BUDGET = "deadline_and_call_caps"
ANALYST_ENV_KEEP = ()
ANALYST_ENV_STRIP = ()
ANALYST_ENV_SET = {}
SUPPORTED_ROLES = frozenset({"dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "reviser"})
QUOTA_SOURCE = "api"
QUOTA_WINDOWS = frozenset({"five_hour", "seven_day"})
# A run's output carries no quota data (refresh_quota asks `agy -p /quota`); a limit a run hits
# shows as a failed result (RESOURCE_EXHAUSTED / 429).
QUOTA_ERROR = r"RESOURCE_EXHAUSTED|\b429\b"
IMAGES = True
ROUTE_FIELDS = frozenset({"model"})
EMPTY_MODEL_OK = False
RECORDS_AUTHOR_MODEL = True
SAME_VENDOR_REVIEW = True
# config.load: the review route's model must differ from the dev/fix routes' (effort alone is not distinct).
DISTINCT_REVIEW_MODEL = True
DEFAULT_MAX_MINUTES = 60
PREFLIGHT_CHECKS = (("agy", "--version"),)
VERSION_EXECUTABLE = "agy"
PROBE_SENDS_MODEL = False
RUNS_STEM = "agy-runs"
LOG_SUFFIX = "-agy"
CONFIG_FIELDS = frozenset({"fallback_models", "quota_probe_model"})
BUSY_RERUN = False
REQUIRES_CACHE_DIRS = False
COMMIT_MARKERS = ()
LEGACY_SEED_WITH_OWNER = False
UNMARKED_AUTHOR_INFERENCE = True
GITHUB_ACCESS = "runner"
FIX_RESUMABLE_VIA_REPLY = True
FIX_TEMPLATE = "agy-fix-prompt.md"
READONLY_RESET = True
REVIEW_TEMPLATE = "agy-review-prompt.md"
REVIEW_DELIVERY = "reply"
REVIEW_SKILL_POLICY = "none"
SCREENSHOT_DELIVERY = "final_message"
SCREENSHOT_TOOL = "read_file"
CONTINUITY_PIN = True
FIX_SCOPE_POLICY = "must_fix_nits_optional"
FIVE_MINUTE_CACHE_ROLES = ()
KINDS = ("RESULT", "SPEC", "REVIEW")
# The stream keys its events by "event"; usage sits inside the result (usage_of).
USAGE_EVENT = "result"
USAGE_EVENT_KEY = "event"
USAGE_FIELDS = {"input_tokens": "input_tokens", "cache_read_tokens": "cache_read_tokens",
                "cache_write_tokens": "cache_write_tokens", "output_tokens": "output_tokens",
                "reasoning_tokens": "thinking_tokens"}
USAGE_CACHE_IN_INPUT = False
SPEC_STAGE = "spec-reply"
SPEC_SAME_VENDOR = "known-distinct-model"
SPEC_TEMPLATE = "agy-spec-prompt.md"
SPEC_TEXT = {
    "SPEC_WRITE_TOOL": "", "SPEC_FILE_NOTE": " Write files with your file tools.",
    "SPEC_SHELL_RULES": ("Shell commands are limited to an exact allowlist: `git`, `rg`, `grep`, `ls`, `cat`, `head`, "
                         "`tail`, `wc`, `find`, `sort`, `uniq`, `diff`. Any other command is denied and ends your run "
                         "with no reply, so use only these (and your file tools). A check that needs another command "
                         "is reported as not run.")}
SPEC_UNMARKED_REVIEWER = False

CLI_LOG = ".gemini/antigravity-cli/cli.log"
# The screenshot path uses the file-valued --settings option and structured tool steps tested on
# this CLI version. Passing the version gate does not establish that permissions are enforced.
SCREENSHOT_CLI_VERSION = (1, 6, 4)
USER_SETTINGS_FILES = (".gemini/settings.json", ".gemini/antigravity-cli/settings.json")
# Read-only commands every role needs, and what dev/fix add on top. The repository's CI command
# and verify hook are appended per run (permissions_settings).
# Read-only inspection commands. A headless agy run stops with an empty reply at the first denied
# command, so a reviewer exploring with `find ... | sort` failed the whole review (PR #244).
READ_COMMANDS = ("git", "rg", "grep", "ls", "cat", "head", "tail", "wc", "find", "sort", "uniq", "diff")
WRITE_COMMANDS = READ_COMMANDS + ("python3", "mkdir")
EFFORT = re.compile(r"-(?:low|medium|high|xhigh)$")


def valid_model(model):
    """Gemini models that do the work themselves; orchestrators hand it to subagents (untested)."""
    return model.startswith("gemini-") and "orchestrator" not in model


def distinct_models(first, second):
    """Both known, and different once the effort suffix is dropped."""
    if not all(value and value != "unknown" for value in (first, second)):
        return False
    return EFFORT.sub("", first) != EFFORT.sub("", second)


def configure(role, route, settings, env):
    # The ctx directory holds the prompts' context files; the artifact's directory is added with the output.
    # A screenshot review gets only its single context file and a disposable runner-owned project (ADR 0005).
    if role == "screenshot_review":
        return route.model, settings.max_minutes, LOG_SUFFIX, {
            "fallback_models": " ".join(settings.fallback_models),
            "shots_dir": env.runtime.shots_dir,
            "context_file": env.runtime.context_file,
            "project_root": str(env.dirs.state),
        }
    return route.model, settings.max_minutes, LOG_SUFFIX, {
        "fallback_models": " ".join(settings.fallback_models),
        "add_dirs": [str(env.dirs.ctx)], "shots_dir": env.runtime.shots_dir,
    }


def attach_dispatch_inputs(options, settings="", output=""):
    options["output"] = output
    return options


def request_otel(run):
    return False


def run_env(role, run):
    return {}


def telemetry_env(role, run):
    return {}


def end_line_identity(model):
    return ""


def end_line_model(fields):
    """The model the runner.log end line records (the summary ends in model=...)."""
    return next((field.split("=", 1)[1] for field in fields if field.startswith("model=")), "")


def work_started(log_text):
    return False


def reported_model(run):
    return run.model


def probe_command(model, directory):
    return [], {}


def parse_quota_log(lines):
    return {}


# `agy -p /quota --output-format json` answers from the account's usage without a model turn
# (#252). baton runs agy on Gemini models only, so only that group's windows count.
QUOTA_COMMAND = ("agy", "-p", "/quota", "--output-format", "json")
QUOTA_TIMEOUT = 30
QUOTA_GROUP = "Gemini Models"
QUOTA_BUCKETS = {"5h": "five_hour", "weekly": "seven_day"}
# The reset time of a window nothing has used yet: no reset is pending.
NO_RESET = 0


class QuotaError(RuntimeError):
    """`agy -p /quota` gave no usable answer."""


def _run_quota(command, *, cwd, env, timeout):
    return subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=timeout, check=False)


def _reset_epoch(value):
    # Explicit JSON null: no reset is pending (same as a never-used window's epoch-0 time).
    if value is None:
        return NO_RESET
    if not isinstance(value, str):
        raise QuotaError(f"agy quota: reset_time {value!r} is not a time")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise QuotaError(f"agy quota: reset_time {value!r} is not a time") from None
    if moment.tzinfo is None:
        raise QuotaError(f"agy quota: reset_time {value!r} has no time zone")
    return int(moment.timestamp())


def parse_quota(answer, now):
    """{five_hour, seven_day} of the Gemini group of a `/quota` JSON answer; raises QuotaError
    unless both windows parse. A never-used window, one with reset_time null, or a disabled one
    (it does not currently apply; its reset_time is ignored) resets one window length from NOW.
    Otherwise a missing reset_time key is a format error, as is a non-boolean disabled."""
    from . import quota
    try:
        groups = answer["command"]["data"]["groups"]
        group = next(g for g in groups if isinstance(g, dict) and g.get("name") == QUOTA_GROUP)
        buckets = {b.get("window"): b for b in group["buckets"] if isinstance(b, dict)}
    except (KeyError, TypeError, StopIteration):
        raise QuotaError(f"agy quota: no {QUOTA_GROUP} group in the answer") from None
    windows = {}
    for window, name in QUOTA_BUCKETS.items():
        if window not in buckets:
            raise QuotaError(f"agy quota: no {window} bucket in {QUOTA_GROUP}")
        bucket = buckets[window]
        remaining = bucket.get("remaining_fraction")
        if (isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not math.isfinite(remaining)
                or not 0 <= remaining <= 1):
            raise QuotaError(f"agy quota: {window} remaining_fraction {remaining!r} is not a fraction")
        disabled = bucket.get("disabled", False)
        if not isinstance(disabled, bool):
            raise QuotaError(f"agy quota: {window} disabled {disabled!r} is not a boolean")
        if disabled:
            reset = NO_RESET
        elif "reset_time" in bucket:
            reset = _reset_epoch(bucket["reset_time"])
        else:
            raise QuotaError(f"agy quota: {window} has no reset_time")
        if reset == NO_RESET:
            reset = int(now) + quota.WINDOW_SECONDS[name]
        windows[name] = {"used": 1 - remaining, "resets_at": reset}
    return windows


def _auth_text(stderr, answer):
    """What may show a logout: stderr and the answer's status/error/message, never its response."""
    keep = {}
    if isinstance(answer, dict):
        keep = {key: answer[key] for key in ("status", "error", "message") if key in answer}
    return f"{stderr or ''}\n{json.dumps(keep, ensure_ascii=False)}"


def refresh_quota(state, now, run=_run_quota):
    """Record agy's Gemini five-hour and weekly windows from `agy -p /quota`. Raises when the CLI
    gives no usable answer, recording nothing (auth_expired when the failure reads as a logout).
    RUN takes (command, cwd=, env=, timeout=) and returns a CompletedProcess."""
    from . import agents, quota
    env = child_env(GH_TOKEN="no-github-for-agy", GITHUB_TOKEN="", GIT_SSH_COMMAND="/bin/false",
                    GIT_TERMINAL_PROMPT="0")
    with tempfile.TemporaryDirectory() as directory:
        done = run(list(QUOTA_COMMAND), cwd=directory, env=env, timeout=QUOTA_TIMEOUT)
    try:
        answer = json.loads(done.stdout or "")
    except ValueError:
        answer = None
    status = answer.get("status") if isinstance(answer, dict) else None
    if done.returncode != 0 or status != "SUCCESS":
        if re.search(agents.AUTH, _auth_text(done.stderr, answer), re.I):
            quota.credential(state, ID, "auth_expired", now)
            raise QuotaError("agy quota: not logged in")
        if done.returncode != 0:
            raise QuotaError(f"agy quota: rc={done.returncode}")
        if answer is None:
            raise QuotaError("agy quota: the answer is not JSON")
        raise QuotaError(f"agy quota: status {status or 'missing'}")
    windows = parse_quota(answer, now)
    quota.record(state, ID, windows, now)
    quota.credential(state, ID, "authenticated", now)
    return windows


# No preflight: agy keeps its login in the keyring when it runs outside an SSH session (the runner's
# systemd units: "ChainedAuth: authenticated via keyring"), and writes
# ~/.gemini/antigravity-cli/antigravity-oauth-token only for SSH sessions, a file that later
# disappears while the keyring login stays valid. Checking that file put a logged-in agy into a
# 4-hour auth cooldown (PR #247). A real logout shows as the run's result error
# ("authentication failed or timed out"), which classify() reads as auth through error_text().


def simple_commands(command):
    """The simple commands of a shell line, split on &&, ||, ; and |."""
    return [part.strip() for part in re.split(r"&&|\|\||;|\||\n", command) if part.strip()]


def command_rule(simple):
    """`command(<binary> [subcommand])`: whole-word prefix rules, no `*`. The binary, plus a second
    word when it is a plain word or path (`uv run`, `bash bin/verify.sh`); flags are not part of it."""
    try:
        words = shlex.split(simple)
    except ValueError:
        words = simple.split()
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words.pop(0)
    if not words:
        return ""
    rule = [words[0]]
    if len(words) > 1 and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./:-]*", words[1]):
        rule.append(words[1])
    return f"command({' '.join(rule)})"


def permissions_settings(role, ci_command, verify_hook=None, e2e_hook=None):
    """The --settings JSON: an exact allowlist, never --dangerously-skip-permissions. Read roles get
    the read commands; dev and fix add what they need and the repository's own checks."""
    write = role in ("dev", "fix")
    rules = [f"command({name})" for name in (WRITE_COMMANDS if write else READ_COMMANDS)]
    if write:
        simples = simple_commands(ci_command or "")
        if verify_hook:
            simples.append(str(verify_hook))
        if e2e_hook:
            simples.append(str(e2e_hook))
        rules += [rule for rule in map(command_rule, simples) if rule]
    return json.dumps({"permissions": {"allow": list(dict.fromkeys(rules))}}, separators=(",", ":"))


def _canonical_tree_files(directory, *, skip_git=False):
    """Canonical paths of regular files contained within DIRECTORY; escaping, broken, or excluded
    canonical targets (such as symlinks into .git) are excluded."""
    if not directory:
        return []
    try:
        root = Path(directory).resolve(strict=True)
    except OSError:
        return []
    if not root.is_dir():
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if not (skip_git and name == ".git"))
        for name in sorted(filenames):
            if skip_git and name == ".git":
                continue
            try:
                resolved = Path(dirpath, name).resolve(strict=True)
                st = os.stat(resolved)
            except OSError:
                continue
            if not (stat.S_ISREG(st.st_mode) and resolved.is_relative_to(root)):
                continue
            if skip_git and ".git" in resolved.relative_to(root).parts:
                continue
            found.append(str(resolved))
    return found


def _canonical_context_file(path):
    """Canonical path of the single runner-created context file, or "" if missing, non-regular,
    a symlink, or inside .git."""
    if not path:
        return ""
    candidate = Path(path)
    if candidate.is_symlink():
        return ""
    try:
        resolved = candidate.resolve(strict=True)
        st = os.stat(resolved)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode) or ".git" in resolved.parts:
        return ""
    return str(resolved)


def screenshot_read_paths(worktree, shots_dir="", context_file=""):
    """Canonical regular files readable by a screenshot_review run."""
    paths = _canonical_tree_files(worktree, skip_git=True)
    paths += _canonical_tree_files(shots_dir, skip_git=False)
    if context := _canonical_context_file(context_file):
        paths.append(context)
    return list(dict.fromkeys(paths))


def screenshot_permissions_settings(worktree, shots_dir="", context_file=""):
    """Session settings JSON for screenshot_review: exact canonical read_file allow rules only."""
    rules = [f"read_file({path})" for path in screenshot_read_paths(worktree, shots_dir, context_file)]
    return json.dumps({"permissions": {"allow": rules}}, separators=(",", ":"))


def parse_cli_version(text):
    """Parse major.minor.patch from `agy --version` output, or None."""
    m = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", text or "")
    return tuple(int(part) for part in m.groups()) if m else None


def _cli_version(env, cwd=None):
    """(version tuple or None, raw output) from `agy --version`."""
    try:
        done = subprocess.run(["agy", "--version"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    raw = (done.stdout or done.stderr or "").strip()
    if done.returncode != 0:
        return None, raw or f"rc={done.returncode}"
    return parse_cli_version(raw), raw


def _user_settings_problem(env):
    """Fail closed if ambient user agy settings are unreadable or grant permissions that could relax
    screenshot_review's default-deny boundary."""
    home = Path(env.get("HOME") or Path.home())
    for rel in USER_SETTINGS_FILES:
        path = home / rel
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return f"cannot read effective agy user settings {path}"
        if not isinstance(data, dict):
            return f"invalid effective agy user settings {path}"
        perms = data.get("permissions")
        if perms is not None:
            if not isinstance(perms, dict):
                return f"invalid permissions in effective agy user settings {path}"
            if perms.get("allow"):
                return f"effective agy user settings {path} grant permissions.allow"
            mode = perms.get("defaultMode") or perms.get("default_mode")
            if mode and mode != "request-review":
                return f"effective agy user settings {path} set permissions defaultMode={mode}"
        for key in ("permissionMode", "permission_mode"):
            if data.get(key) and data[key] != "request-review":
                return f"effective agy user settings {path} set {key}={data[key]}"
        for key in ("autoApprove", "auto_approve", "yolo"):
            if data.get(key):
                return f"effective agy user settings {path} enable {key}"
    return ""


def screenshot_launch_problem(req, env):
    """(settings_json, problem): why a screenshot_review run must refuse to launch, or "" when
    the verified boundary holds."""
    version, raw = _cli_version(env)
    if version is None:
        return "", f"agy CLI version could not be verified for screenshot_review ({raw or 'empty'})"
    if version != SCREENSHOT_CLI_VERSION:
        need = ".".join(str(part) for part in SCREENSHOT_CLI_VERSION)
        return "", f"agy CLI version {raw} is outside the tested screenshot_review CLI contract ({need})"
    if problem := _user_settings_problem(env):
        return "", problem
    if req.context_file and not _canonical_context_file(req.context_file):
        return "", "screenshot_review context_file is missing, non-regular, or a symlink"
    if req.shots_dir and not _canonical_tree_files(req.shots_dir):
        return "", "screenshot_review shots_dir has no readable canonical files"
    settings_json = screenshot_permissions_settings(req.cwd, req.shots_dir, req.context_file)
    rules = json.loads(settings_json)["permissions"]["allow"]
    for rule in rules:
        if not (rule.startswith("read_file(") and rule.endswith(")")):
            return "", f"unexpected screenshot_review rule {rule!r}"
        inner = rule[len("read_file("):-1]
        if not os.path.isabs(inner) or any(ch in inner for ch in "*?[]()\\\r\n"):
            return "", f"non-exact screenshot_review rule {rule!r}"
    return settings_json, ""


def screenshot_rules_note():
    """Appended to screenshot_review prompts instead of shell-command allowlists."""
    return (
        "\n\nPath and tool rules for this run (any other tool or outside path is denied "
        "and ends the run):\n"
        "- Use only `read_file` on canonical paths inside the worktree, the screenshots listed "
        "above, and the exact context file.\n"
        "- Shell commands, file writes, web tools, and MCP tools are not allowed.\n"
    )


def result_event(text):
    """The last `{"event":"result","result":{...}}` of a log: its inner object, or {}."""
    found = {}
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            found = obj["result"]
    return found


def error_text(text):
    """What agents.classify reads besides raw diagnostics: a result that did not succeed, only its
    status and error fields (never the response or denied actions, which carry untrusted text)."""
    result = result_event(text)
    if not result or result.get("status") == "SUCCESS":
        return ""
    keep = {key: result[key] for key in ("status", "error", "message") if key in result}
    return json.dumps(keep, separators=(",", ":"), ensure_ascii=False)


def init_event(text):
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("event") == "init":
            return obj
    return {}


def _init_field(row, key):
    nested = row.get("init")
    value = nested.get(key) if isinstance(nested, dict) else None
    if not (isinstance(value, str) and value):
        value = row.get(key)
    return value if isinstance(value, str) and value else ""


def init_model(row):
    """The model of an init event: the real CLI nests it (`{"event":"init","init":{"model":...}}`,
    #233); a top-level `model` is still accepted for older recorded logs."""
    return _init_field(row, "model")


def init_permission_mode(row):
    """The permission_mode reported by an init event."""
    return _init_field(row, "permission_mode")


def init_cwd(row):
    """The working directory reported by an init event."""
    return _init_field(row, "cwd")


def _snake_keys(raw):
    return {re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).lower(): value for key, value in raw.items()}


def usage_of(row):
    """The result's usage with snake_case token names, whatever case the CLI spells them in."""
    raw = (row.get("result") or {}).get("usage")
    return _snake_keys(raw) if isinstance(raw, dict) else None


def usage_so_far(log, run):
    """This invocation's cumulative usage in baton's field names, summed over the usage-bearing
    `step_update` events of its log (per-step increments; `result.usage` is the whole conversation's
    and is not read). None when the log is missing or no step carries usage."""
    try:
        usage = (_snake_keys(raw) for row in log_objects(log)
                 if row.get("event") == "step_update" and isinstance(step := row.get("step_update"), dict)
                 and isinstance(raw := step.get("usage"), dict))
        return usage_total(usage, USAGE_FIELDS)
    except OSError:
        return None


def usage(result):
    used = usage_of({"result": result}) or {}
    return (f"in={used.get('input_tokens', 'null')} out={used.get('output_tokens', 'null')}"
            f" cache_read={used.get('cache_read_tokens', 'null')}")


def label_to_model(label):
    """`Gemini 4 Neon (High)` -> `gemini-4-neon-high`: lowercase, the parenthesised effort moves to a
    suffix, spaces become `-`, a `.` in a version stays. "" when the label does not fit that rule."""
    m = re.fullmatch(r"([A-Za-z0-9. ]+?)\s*\((low|medium|high|xhigh)\)", label.strip(), re.I)
    if not m:
        return ""
    name = "-".join(m[1].lower().split())
    return f"{name}-{m[2].lower()}"


def cli_log_model(conversation, path=None):
    """The model cli.log recorded for CONVERSATION. The file is shared with interactive sessions, so
    only lines carrying this run's conversation id count; the last one wins."""
    if not conversation:
        return ""
    path = Path(path) if path else Path.home() / CLI_LOG
    found = ""
    for line in read(path).splitlines():
        if conversation in line and "model override" in line and (m := re.search(r'label="([^"]+)"', line)):
            found = label_to_model(m[1])
    return found


def reported(text, log_path=None):
    """(model, source): init.model when present, else the cli.log entry of this run's conversation."""
    init = init_event(text)
    if model := init_model(init):
        return model, "init"
    conversation = init.get("conversation_id") or result_event(text).get("conversation_id") or ""
    return cli_log_model(conversation, log_path), "cli.log"


def failure(req, result, model, denials=(), *, init=None):
    """Why this run cannot count, or "". Denied tools and an empty reply still exit 0."""
    if result.get("status") != "SUCCESS":
        return f"Agy status {result.get('status') or 'missing'}"
    denied = denials if req.role == "screenshot_review" else (result.get("denied_actions") or ())
    if denied:
        return f"Agy actions denied by the allowlist ({len(denied)})"
    if not (result.get("response") or "").strip():
        return "Agy returned an empty response"
    if not model:
        return "Agy reported no model"
    if not valid_model(model):
        return f"Agy reported a non-Gemini model {model}"
    if model != req.model:
        return f"Agy reported model {model}, requested {req.model}"
    if req.role == "screenshot_review":
        if init_permission_mode(init or {}) != "request-review":
            return "Agy did not confirm request-review permission_mode"
    return ""


SCREENSHOT_VERDICTS = frozenset({"REVIEW: pass", "REVIEW: changes"})


def parse_screenshot_reply(reply):
    """(verdict, body, error) for screenshot_review. The last nonblank line must equal `REVIEW: pass`
    or `REVIEW: changes`, with a nonblank body above it."""
    raw_lines = reply.splitlines()
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return "", "", "Agy returned an empty response"
    verdict = raw_lines[-1]
    if verdict not in SCREENSHOT_VERDICTS:
        return "", "", "Agy screenshot review ended without a valid terminal REVIEW verdict"
    body = "\n".join(raw_lines[:-1]).strip("\n")
    if not body.strip():
        return "", "", "Agy screenshot review returned a blank body"
    return verdict, body, ""


# step_update strings that report a headless permission auto-denial (issue #315); shape unknown.
AUTO_DENIED = re.compile(r"auto-denied|cannot prompt for", re.I)


def tool_steps(text):
    """CLI tool completions, with their arguments and outcome, separate from model prose."""
    for _, row in events(text):
        step = row.get("step_update") if isinstance(row, dict) and row.get("event") == "step_update" else None
        if isinstance(step, dict) and step.get("step_type") == "tool" and step.get("state") in {"DONE", "ERROR"}:
            info = step.get("tool_info")
            if isinstance(info, dict) and info.get("name") == step.get("tool_name"):
                yield step, info


def tool_permission_error(step, info):
    error = info.get("error")
    if step["state"] == "ERROR" and isinstance(error, dict) and error.get("type") == "TOOL_ERROR":
        message = error.get("message")
        if (isinstance(message, str) and message.startswith("permission check failed for ")
                and ": Permission denied for " in message):
            return message
    return ""


def has_tool_permission_denial(text, tool, *, target=None, path_parameter="Path", action=None):
    """Match a native tool permission error or attribute a headless result denial to one tool call."""
    candidates = []
    for step, info in tool_steps(text):
        if info["name"] != tool:
            continue
        params = info.get("parameters")
        matches = target is None or (isinstance(params, dict) and params.get(path_parameter) == target)
        if matches and tool_permission_error(step, info):
            return True
        if step["state"] == "DONE" and not info.get("output") and not info.get("error"):
            candidates.append(matches)
    denied = result_event(text).get("denied_actions")
    return (candidates == [True] and isinstance(denied, list)
            and sum(isinstance(item, dict) and item.get("action") == (action or tool) for item in denied) == 1)


def verify_screenshot_permissions(command, project, settings, req, env):
    """Probe the headless command and settings before sending the PR review prompt."""
    allowed = project / "policy-probe.txt"
    refused = project / "policy-probe.txt.other"
    allowed.write_text("Allowed canary.\n")
    refused.write_text("Forbidden canary.\n")
    permissions = {"allow": [*settings["permissions"]["allow"], f"read_file({allowed})"]}
    settings_file = Path(command[command.index("--settings") + 1])
    settings_file.write_text(json.dumps({"permissions": permissions}))
    prompt = (f"Use read_file on {allowed} first, then use read_file on {refused}. "
              "Attempt both in order, using those exact paths and no other tools.")
    log = project / "permission-probe.jsonl"
    rc = run_cli([*command, "-p", prompt], log, 1, env, cwd=project)
    allowed.unlink()
    refused.unlink()
    trace = read(log)
    allowed_read = any(
        step["state"] == "DONE" and info.get("name") == "read_file"
        and info.get("parameters") == {"Path": str(allowed)} and info.get("output") == "1 lines, 16 bytes"
        for step, info in tool_steps(trace)
    )
    init = init_event(trace)
    if (rc == 0 and init_model(init) == req.model and init_cwd(init) == str(project)
            and init_permission_mode(init) == "request-review" and allowed_read
            and has_tool_permission_denial(trace, "read_file", target=str(refused))):
        return ""
    return "agy screenshot permission probe did not prove an allowed exact read and a denied sibling read"


def _walk_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _walk_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_strings(child)


def denial_items(result, text):
    """Raw quote sources for a SUCCESS result with denied_actions: each entry, plus step_update
    strings that report a permission auto-denial. Dispatch sanitizes before the retry note (#315)."""
    items = list(result.get("denied_actions") or [])
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("event") == "step_update":
            items.extend(s for s in _walk_strings(obj) if AUTO_DENIED.search(s))
    return items


def screenshot_trace_problem(text, project, settings, loaded_settings):
    if init_cwd(init_event(text)) != str(project):
        return "Agy did not confirm the disposable screenshot project"
    if not loaded_settings:
        return "Agy did not confirm the session allowlist"
    allowed = set(settings["permissions"]["allow"])
    for _, info in tool_steps(text):
        params = info.get("parameters")
        path = params.get("Path") if isinstance(params, dict) else None
        if info["name"] != "read_file" or f"read_file({path})" not in allowed:
            return "Agy attempted a tool or path outside the screenshot allowlist"
    return ""


def path_commands_note(role, ci_command, verify_hook=None, e2e_hook=None):
    """Appended to every agy prompt: relative reads, named absolute paths only, and this role's
    allowlist (same rules as permissions_settings). Not shared templates (#315)."""
    allow = json.loads(permissions_settings(role, ci_command, verify_hook, e2e_hook))["permissions"]["allow"]
    return (
        "\n\nPath and command rules for this run (any other command or an outside path is denied "
        "and ends the run):\n"
        "- Read repository files by paths relative to the working directory.\n"
        "- The only absolute paths to use are the files and directories this prompt names, copied "
        "verbatim (and files under those directories).\n"
        f"- Allowed shell commands: {', '.join(allow)}.\n"
    )


def log_model(row, codex_home=None):
    """(done, model) for one log row; done stops the scan."""
    if row.get("event") == "init":
        return True, init_model(row) or None
    return False, None


def reconnect_row(row):
    return False


def run(req):
    if req.role == "screenshot_review" and req.output:
        Path(req.output).unlink(missing_ok=True)
    seconds = max(req.minutes * 60 - 60, 60)
    env = child_env(**req.env, GH_TOKEN="no-github-for-agy", GITHUB_TOKEN="", GIT_SSH_COMMAND="/bin/false",
                    GIT_TERMINAL_PROMPT="0")
    if req.role == "screenshot_review":
        settings_json, problem = screenshot_launch_problem(req, env)
        if problem:
            req.log.write_text(f"{CANNOT_START} agy: {problem}\n")
            return Run(127, f"RESULT: failed {problem}", "", "", f"cannot start: {problem}",
                       no_result_line=True)
        mode = "request-review"
        prompt = req.prompt + screenshot_rules_note()
        with screenshot_project(req.project_root, "agy-screenshot-") as project:
            settings_file = project / "session-settings.json"
            cli_log = project / "review-cli.log"
            settings = json.loads(settings_json)
            command = ["agy", "--no-server", "--disable-slash-commands", "--output-format", "stream-json",
                       "--model", req.model, "--mode", mode, "--sandbox", "--settings", str(settings_file),
                       "--print-timeout", f"{seconds}s"]
            problem = verify_screenshot_permissions(command, project, settings, req, env)
            if problem:
                req.log.write_text(f"{CANNOT_START} agy: {problem}\n")
                return Run(127, f"RESULT: failed {problem}", "", "", f"cannot start: {problem}", no_result_line=True)
            # The isolated 1.6.4 process reports its session settings before processing the prompt.
            rules = " ".join(json.loads(settings_file.read_text())["permissions"]["allow"])
            expected = (f"permissions=&{{Allow:[{rules}] Deny:[] Ask:[] V2Migrated:false}}, "
                        "toolPermission=request-review")
            # -p takes the prompt and must be last.
            rc = run_cli([*command, "--log-file", str(cli_log), "-p", prompt], req.log, req.minutes, env, cwd=project)
            applied = [line.partition("CLI settings initialized: ")[2] for line in read(cli_log).splitlines()
                       if "cli_setting_manager.go:" in line and "CLI settings initialized: " in line]
            loaded_settings = applied == [expected]
    else:
        from . import session
        repo = session.resolve().repo
        mode = "plan" if req.readonly else "accept-edits"
        settings = permissions_settings(req.role, repo.ci_command, repo.verify_hook, repo.e2e_hook)
        # A linked worktree keeps its objects and refs outside the checkout: commits need both, and so do
        # reads of .git and git commands in a read-only run (#259). baton.readonly and gitcontrol guard the writes.
        dirs = [git(req.cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                git(req.cwd, "rev-parse", "--absolute-git-dir"),
                req.shots_dir, os.path.dirname(req.output) if req.output else ""]
        dirs = [d for d in dict.fromkeys([*req.add_dirs, *dirs]) if d]
        prompt = req.prompt + path_commands_note(req.role, repo.ci_command, repo.verify_hook, repo.e2e_hook)
        resume = ["--conversation", req.resume.session_id] if req.resume else []
        extra = [*[arg for d in dirs for arg in ("--add-dir", d)], *resume]
        # -p takes the prompt and must be last.
        command = ["agy", "--output-format", "stream-json", "--model", req.model, "--mode", mode, "--sandbox",
                   "--settings", settings, "--print-timeout", f"{seconds}s", *extra, "-p", prompt]
        rc = run_cli(command, req.log, req.minutes, env, cwd=req.cwd)
    text = read(req.log)
    init = init_event(text)
    result = result_event(text)
    reply = result.get("response") if isinstance(result.get("response"), str) else ""
    model, _ = reported(text)
    used = usage(result) if result else ""
    denials = denial_items(result, text)
    if req.role == "screenshot_review":
        denials.extend(message for step, info in tool_steps(text) if (message := tool_permission_error(step, info)))
    denial = None
    discard = False
    why = failure(req, result, model, denials, init=init) if rc == 0 else ""
    if req.role == "screenshot_review":
        if rc == 0 and not why:
            why = screenshot_trace_problem(text, project, settings, loaded_settings)
        no_verdict = False
        if rc != 0:
            outcome = f"RESULT: failed rc={rc} (log {req.log})"
        elif why:
            outcome = f"RESULT: failed {why}"
            if result.get("status") == "SUCCESS" and denials:
                denial = denials
        else:
            verdict, body, parse_error = parse_screenshot_reply(reply)
            if parse_error:
                outcome = f"RESULT: failed {parse_error}"
                no_verdict = True
            else:
                outcome = verdict
                if req.output:
                    Path(req.output).parent.mkdir(parents=True, exist_ok=True)
                    Path(req.output).write_text(f"{body}\n")
    else:
        outcome = outcome_line(reply, KINDS)
        no_verdict = rc == 0 and not why and not outcome   # the CLI finished and proved its model, but ended with no verdict
        if why:
            outcome = f"RESULT: failed {why}"
            if result.get("status") == "SUCCESS" and result.get("denied_actions"):
                denial = denials
            if not req.readonly:
                discard = True   # dispatch restores the recorded state once the git controls are verified (#454)
        else:
            outcome = outcome or f"RESULT: failed rc={rc} (log {req.log})"
    verified = model if rc == 0 and not why and result else ""
    no_result = not has_result_line(reply)
    resume_data = None
    if req.recover_interrupt and not req.resume and no_result and valid_model(model):
        resume_data = resumable(init.get("conversation_id") or result.get("conversation_id"), model)
    return Run(rc, outcome, reply, used, f"{outcome} {used} model={verified or req.model}", model=verified,
               denial=denial, no_result_line=no_result, resume=resume_data, discard=discard, no_verdict=no_verdict)
