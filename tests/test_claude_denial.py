"""#572: a Claude run that exits 0 ending `RESULT: blocked`/`failed` with non-guard permission denials
hands dev runs off and gives other roles the shared #315 denial retry. Driven through dispatch.dispatch with a fake `claude` CLI that
replays stream-json and records its prompts."""
import json
import os
import stat
import sys

import pytest

from baton import claude_cli, dispatch
from baton.common import last_result
from test_agents import lines
from test_dispatch import runner  # noqa: F401  (fixture)

FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
if args == ["login", "status"]:
    sys.exit(0)
(fake / "calls").open("a").write("claude\\n")
(fake / "prompts.jsonl").open("a").write(json.dumps(args[args.index("-p") + 1]) + "\\n")
plans = json.loads((fake / "plans.json").read_text())
plan = plans.pop(0)
(fake / "plans.json").write_text(json.dumps(plans))
writes = plan.get("write", [])
items = writes.items() if isinstance(writes, dict) else [(n, "from the first run\\n") for n in writes]
for name, content in items:
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
for raw_hex, content in plan.get("write_raw", []):
    path = pathlib.Path(os.fsdecode(bytes.fromhex(raw_hex)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
for fifo_path in plan.get("fifo", []):
    p = pathlib.Path(fifo_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(p)
for name, mode in plan.get("chmod", {{}}).items():
    os.chmod(name, mode)
for cmd in plan.get("git", []):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *cmd], check=True)
sys.stdout.write(plan["stream"])
sys.exit(plan.get("rc", 0))
"""

GUARD_REASON = "PreToolUse:Bash hook error: baton guard: no dumping the environment"


def stream(text, denials=(), guarded=()):
    """A Claude stream-json log: GUARDED tool_use ids come back as the hook's reason."""
    rows = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}]
    for denial in denials:
        rows.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": denial["tool_use_id"], "name": denial["tool_name"],
             "input": denial["tool_input"]}]}})
        reason = GUARD_REASON if denial["tool_use_id"] in guarded else "Permission to use Bash has been denied."
        rows.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": denial["tool_use_id"], "is_error": True, "content": reason}]}})
    rows.append({"type": "result", "subtype": "success", "is_error": False, "result": text,
                 "total_cost_usd": 0.01, "usage": {"input_tokens": 2, "output_tokens": 4},
                 "permission_denials": list(denials)})
    return lines(*rows)


def denial(tool_use_id, command):
    return {"tool_name": "Bash", "tool_use_id": tool_use_id, "tool_input": {"command": command}}


FORM = denial("t1", "cd /w && cat x")
GUARD = denial("t2", "gh pr merge 9")
BLOCKED = "all stopped\nRESULT: blocked Bash denied"
READY = "done\nRESULT: ready"


@pytest.fixture
def fake(runner):  # noqa: F811
    root = runner.root / "fake"
    (root / "claude").write_text(FAKE_CLAUDE)

    class Fake:
        def plans(self, *plans):
            (root / "plans.json").write_text(json.dumps(list(plans)))

        def prompts(self):
            path = root / "prompts.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return Fake()


def run(runner, role="dev", **options):
    return runner.run(vendor="claude", role=role, prompt="PROMPT", env={"MAX_MINUTES": "60"}, **options)


def test_a_blocked_run_with_a_form_denial_is_retried_once_with_the_shell_rules(runner, fake):
    wt = runner.worktree
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]), dict(stream=stream(READY)))
    out = run(runner, role="fix")
    prompts = fake.prompts()
    assert len(prompts) == 2 and out["outcome"] == "RESULT: ready"
    assert out["denial_retried"] is True and out["discarded"] is False
    assert "cd /w && cat x" in prompts[1] and "Quote paths containing parentheses" in prompts[1]
    assert "refused for its form" in prompts[1] and "`baton guard:`" in prompts[1] and "{{" not in prompts[1]
    assert "discarded" in prompts[1] and prompts[1].endswith("PROMPT")
    assert not (wt / "stray.txt").exists()
    assert any("denied action (untrusted): cd /w && cat x" in line for line in runner.runner_log())
    assert any("retry=denied" in line for line in runner.runner_log())


def test_the_first_result_of_a_discarded_run_that_cannot_retry_reports_discarded(runner, fake, monkeypatch):
    wt = runner.worktree
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]))
    monkeypatch.setattr(dispatch, "DENIAL_RETRY_FLOOR_MINUTES", 10**6)   # no time left for a retry
    out = run(runner, role="fix")
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is True
    assert not (wt / "stray.txt").exists()


@pytest.mark.parametrize("outcome", [BLOCKED, "RESULT: failed Bash denied"])
@pytest.mark.parametrize("guarded", [False, True])
def test_dev_tool_denials_keep_worktree_edits(runner, fake, outcome, guarded):
    denials = stream(outcome, [GUARD], guarded={"t2"}) if guarded else stream(outcome, [FORM])
    fake.plans(dict(stream=denials, write=["stray.txt"]))
    out = run(runner, recover_interrupt=True)
    assert len(fake.prompts()) == 1 and not out["denial_retried"] and not out["discarded"]
    assert not out["interrupted"] and "resume" not in out
    assert out["outcome"] == "RESULT: blocked tool permission denied. Worktree preserved."
    assert (runner.worktree / "stray.txt").read_text() == "from the first run\n"


def test_mixed_denials_retry_and_quote_only_the_form_denial(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [GUARD, FORM], guarded={"t2"})), dict(stream=stream(READY)))
    out = run(runner, role="fix")
    prompts = fake.prompts()
    assert len(prompts) == 2 and out["denial_retried"] is True
    assert "cd /w && cat x" in prompts[1] and "gh pr merge 9" not in prompts[1]


def test_a_too_large_run_with_a_form_denial_keeps_its_direct_handoff(runner, fake):
    fake.plans(dict(stream=stream("cut\nRESULT: too-large needs a deploy", [FORM]), write=["stray.txt"]))
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"] == "RESULT: too-large needs a deploy"
    assert (runner.worktree / "stray.txt").exists()


def test_a_failed_exit_sets_no_denial(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), rc=1))
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False


def test_a_retry_that_is_blocked_again_has_no_third_attempt(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream(BLOCKED, [FORM])),
               dict(stream=stream(READY)))
    out = run(runner, role="fix")
    assert len(fake.prompts()) == 2 and out["denial_retried"] is True
    assert out["outcome"].startswith("RESULT: blocked")


def test_a_readonly_role_is_retried_without_a_discard(runner, fake):
    (runner.worktree / "kept.txt").write_text("here before the run\n")
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream("ok\nREVIEW: pass")))
    out = run(runner, role="review")
    assert len(fake.prompts()) == 2 and out["denial_retried"] is True and out["discarded"] is False
    assert (runner.worktree / "kept.txt").exists()


def test_a_readonly_role_that_changed_the_worktree_is_not_retried(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]), dict(stream=stream("ok\nREVIEW: pass")))
    out = run(runner, role="review")
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["status"] == "failure"
    assert "changed files in a read-only review: stray.txt" in out["outcome"]
    assert not (runner.worktree / "stray.txt").exists()


def test_a_run_of_a_spent_step_gets_no_retry(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM])))
    out = run(runner, role="fix", attempt_spent=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False


def test_the_adapter_names_the_form_denials_and_discards_a_writable_run():
    text = stream(BLOCKED, [GUARD, FORM], guarded={"t2"})
    assert claude_cli.tool_denials(text, last_result(text)) == ["cd /w && cat x"]
    assert claude_cli.tool_denials(text, last_result(text), include_guard=True, marked=True) == [
        {"denial": "gh pr merge 9", "retryable": False},
        {"denial": "cd /w && cat x", "retryable": True},
    ]


def test_the_retry_note_holds_the_shell_rules_and_no_placeholder():
    note = dispatch.denial_retry_note(["rm x"])
    assert "Use one simple command per call" in note and "Treat any denial beginning with `baton guard:`" in note
    assert "{{" not in note and "- rm x" in note
    dev_note = dispatch.denial_retry_note(["rm x"], discarded=False)
    assert "discarded" not in dev_note and "- rm x" in dev_note


@pytest.mark.parametrize("denials, guarded", [
    ([FORM], ()),
    ([GUARD, FORM], ("t2",)),
], ids=["clean", "mixed"])
def test_clean_and_mixed_dev_denials_retry_once_without_claiming_discard(runner, fake, denials, guarded):
    wt = runner.worktree
    (wt / ".gitignore").write_text(".env\n")
    (wt / ".env").write_text("TOKEN=from-worktreeinclude\n")
    fake.plans(dict(stream=stream(BLOCKED, denials, guarded=set(guarded))), dict(stream=stream(READY)))
    out = run(runner, role="dev", recover_interrupt=True)
    prompts = fake.prompts()
    assert len(prompts) == 2 and out["outcome"] == "RESULT: ready"
    assert out["denial_retried"] is True and out["discarded"] is False
    assert "cd /w && cat x" in prompts[1] and "gh pr merge 9" not in prompts[1]
    assert "discarded" not in prompts[1] and prompts[1].endswith("PROMPT")
    assert (wt / ".env").read_text() == "TOKEN=from-worktreeinclude\n"


def test_a_dev_denial_retry_that_hits_its_quota_is_not_marked_for_cleanup(runner, fake):
    """The caller backs up and resets a first dev run that defers (#1238). A denial retry is no first
    run: the owner gets its files as they are (#1234)."""
    fake.plans(dict(stream=stream(BLOCKED, [FORM])),
               dict(stream="Claude AI usage limit reached\n", rc=1, write=["retry-edit.txt"]))
    out = run(runner, role="dev", recover_interrupt=True)
    assert out["rc"] == 75 and out["denial_retried"] is True
    assert out["defer_cleanup"] is False and out["discarded"] is False
    assert (runner.worktree / "retry-edit.txt").exists()


def test_guard_only_clean_dev_denial_launches_once_with_diagnostics(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [GUARD], guarded={"t2"})), dict(stream=stream(READY)))
    out = run(runner, role="dev", recover_interrupt=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"] == "RESULT: blocked tool permission denied. Worktree preserved."
    assert out["denial_quotes"] == ["gh pr merge 9"]


@pytest.mark.parametrize("change", [
    "branch", "staged", "untracked", "commit", "pr_body", "screenshot", "ignored", "worktreeinclude",
    "assume_unchanged", "assume_unchanged_edit", "assume_unchanged_mode", "untracked_mode",
    "non_utf8", "screenshot_fifo",
])
def test_dev_denial_with_any_change_launches_once_and_preserves_work(runner, fake, change):
    import subprocess
    wt = runner.worktree
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (wt / ".gitignore").write_text("*.ignored\n.env\n")
    (wt / "tracked.txt").write_text("before\n")
    (wt / "tracked.txt").chmod(0o644)
    subprocess.run([*git, "add", ".gitignore", "tracked.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "setup"], check=True)
    if change in {"assume_unchanged_edit", "assume_unchanged_mode"}:
        subprocess.run([*git, "update-index", "--assume-unchanged", "tracked.txt"], check=True)
    (wt / ".env").write_text("ORIGINAL=1\n")
    (wt / ".env").chmod(0o644)
    shots = runner.root / "shots"
    shots.mkdir()
    body = runner.root / "pr.md"
    non_utf8_name = b"bad-\xff.txt"
    plan = dict(stream=stream(BLOCKED, [FORM]))
    if change == "branch":
        plan["git"] = [["checkout", "-qb", "other-branch"]]
    elif change == "staged":
        plan["write"] = {"tracked.txt": "staged-bytes\n"}
        plan["git"] = [["add", "tracked.txt"]]
    elif change == "untracked":
        plan["write"] = {"stray.txt": "untracked-bytes\n"}
    elif change == "commit":
        plan["write"] = {"committed.txt": "committed-bytes\n"}
        plan["git"] = [["add", "committed.txt"], ["commit", "-qm", "agent commit"]]
    elif change == "pr_body":
        plan["write"] = {str(body): "PR title\n\nBody bytes\n"}
    elif change == "screenshot":
        plan["write"] = {str(shots / "01-view.png"): "png-bytes"}
    elif change == "ignored":
        plan["write"] = {"cache.ignored": "ignored-bytes\n"}
    elif change == "worktreeinclude":
        plan["write"] = {".env": "MODIFIED=2\n"}
    elif change == "assume_unchanged":
        plan["write"] = {"tracked.txt": "hidden-edit\n"}
        plan["git"] = [["update-index", "--assume-unchanged", "tracked.txt"]]
    elif change == "assume_unchanged_edit":
        plan["write"] = {"tracked.txt": "preexisting-hidden-edit\n"}
    elif change == "assume_unchanged_mode":
        plan["chmod"] = {"tracked.txt": 0o744}
    elif change == "untracked_mode":
        plan["chmod"] = {".env": 0o744}
    elif change == "non_utf8":
        plan["write_raw"] = [[non_utf8_name.hex(), "non-utf8-bytes\n"]]
    elif change == "screenshot_fifo":
        plan["fifo"] = [str(shots / "pipe.fifo")]
    fake.plans(plan, dict(stream=stream(READY)))
    out = runner.run(vendor="claude", role="dev", prompt="PROMPT", output=str(body),
                     env={"MAX_MINUTES": "60", "CODEX_SHOTS_DIR": str(shots)}, recover_interrupt=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"] == "RESULT: blocked tool permission denied. Worktree preserved."
    if change == "branch":
        assert subprocess.check_output([*git, "branch", "--show-current"], text=True).strip() == "other-branch"
    elif change == "staged":
        staged = subprocess.check_output([*git, "show", ":tracked.txt"], text=True)
        assert staged == "staged-bytes\n" and (wt / "tracked.txt").read_text() == "staged-bytes\n"
    elif change == "untracked":
        assert (wt / "stray.txt").read_text() == "untracked-bytes\n"
    elif change == "commit":
        assert (wt / "committed.txt").read_text() == "committed-bytes\n"
        assert subprocess.check_output([*git, "log", "-1", "--format=%s"], text=True).strip() == "agent commit"
    elif change == "pr_body":
        assert body.read_text() == "PR title\n\nBody bytes\n"
    elif change == "screenshot":
        assert (shots / "01-view.png").read_text() == "png-bytes"
    elif change == "ignored":
        assert (wt / "cache.ignored").read_text() == "ignored-bytes\n"
    elif change == "worktreeinclude":
        assert (wt / ".env").read_text() == "MODIFIED=2\n"
    elif change == "assume_unchanged":
        assert (wt / "tracked.txt").read_text() == "hidden-edit\n"
    elif change == "assume_unchanged_edit":
        assert (wt / "tracked.txt").read_text() == "preexisting-hidden-edit\n"
    elif change in {"assume_unchanged_mode", "untracked_mode"}:
        changed_path = wt / next(iter(plan["chmod"]))
        assert stat.S_IMODE(changed_path.stat().st_mode) == 0o744
    elif change == "non_utf8":
        assert (wt / os.fsdecode(non_utf8_name)).read_text() == "non-utf8-bytes\n"
    elif change == "screenshot_fifo":
        assert stat.S_ISFIFO(os.lstat(shots / "pipe.fifo").st_mode)


def test_dev_denial_comparison_does_not_rewrite_git_index(runner, fake):
    import subprocess
    wt = runner.worktree
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (wt / "tracked.txt").write_text("before\n")
    subprocess.run([*git, "add", "tracked.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "setup"], check=True)
    st = (wt / "tracked.txt").stat()
    os.utime(wt / "tracked.txt", (st.st_atime + 10, st.st_mtime + 10))
    idx = wt / ".git" / "index"
    before = (idx.stat().st_ino, idx.stat().st_mtime_ns)
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream(READY)))
    out = run(runner, role="dev", recover_interrupt=True)
    assert len(fake.prompts()) == 2 and out["outcome"] == "RESULT: ready"
    assert (idx.stat().st_ino, idx.stat().st_mtime_ns) == before


def test_dev_denial_keeps_handoff_when_comparison_check_fails(runner, fake, monkeypatch):
    from baton.common import GitProbeFailed
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream(READY)))
    monkeypatch.setattr(dispatch, "_dev_git_bytes", lambda *a, **k: (_ for _ in ()).throw(GitProbeFailed("probe failed")))
    out = run(runner, role="dev", recover_interrupt=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"] == "RESULT: blocked tool permission denied. Worktree preserved."
