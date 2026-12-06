"""The failure report and the log copy of a failed verification (#590), through `Runner.verify`
running the real bin/verify.sh with a verify hook that prints a fixture and exits non-zero."""
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from baton import claude_cli, agy_cli, codex_cli, fix, recovery, verify_report
from baton.common import child_env
from test_fix import BIN, PR, env_ctx, fix_worktree, run   # noqa: F401  (fixtures)

MARKER = "Last 200 lines:"
PLAYWRIGHT_FAILURE = """\
  1) [chromium] › e2e/progress.spec.ts:42:5 › shows the progress ───────────────────────

    Error: expect(locator).toBeVisible() failed

    Locator: getByText('0 of 3')
    Expected: visible
    Timeout: 5000ms
    Error: element(s) not found

      41 |   await page.goto('/')
    > 42 |   await expect(page.getByText('0 of 3')).toBeVisible()

  1 failed
    [chromium] › e2e/progress.spec.ts:42:5 › shows the progress
"""


@pytest.fixture
def real_verify(run, monkeypatch):
    """verify.sh as shipped; install(log, artifacts, passes_after) sets what the hook prints and writes."""
    (run.bin / "verify.sh").unlink()
    (run.bin / "verify.sh").symlink_to(BIN / "verify.sh")
    hook = run.root / "fixture-hook.sh"
    monkeypatch.setattr(fix, "child_env", lambda **kw: child_env(**{**kw, "VERIFY_HOOK": str(hook)}))

    def install(log, artifacts=(), passes_after=None):
        (run.root / "fixture.log").write_text(log)
        lines = ["#!/bin/bash"]
        if passes_after is not None:
            lines += [f'n=$(cat "{run.root}/count" 2>/dev/null || echo 0)', f'echo $((n+1)) > "{run.root}/count"',
                      f'(( n >= {passes_after} )) && exit 0']
        for rel, content in artifacts:
            lines.append(f'mkdir -p "$VERIFY_ARTIFACTS/$(dirname "{rel}")"')
            if isinstance(content, int):
                lines.append(f'head -c {content} /dev/zero | tr "\\0" x > "$VERIFY_ARTIFACTS/{rel}"')
            else:
                lines.append(f'printf %s {json.dumps(content)} > "$VERIFY_ARTIFACTS/{rel}"')
        lines += [f'cat "{run.root}/fixture.log"', "exit 1"]
        hook.write_text("\n".join(lines) + "\n")
        hook.chmod(0o755)
    return install


def failure_text():
    return (Path(env_ctx()) / f"pr-{PR}-verify-failure.txt").read_text()


def head_of_failure():
    return failure_text().split(MARKER)[0]


def webserver(n=3000):
    return "".join(f"[WebServer] GET /api/item/{i} 200 in 3ms " + "x" * 120 + "\n" for i in range(n))


def log_copy():
    return Path(env_ctx()) / f"pr-{PR}-verify-log.txt"


def fails(run):
    run.agent({"commit": True}, {"commit": True})
    return run.verify()


def test_a_playwright_failure_buried_in_web_server_output_leads_the_failure_text(run, real_verify):
    real_verify(webserver() + PLAYWRIGHT_FAILURE + webserver(),
                [("t1/error-context.md", "# Page snapshot"), ("t1/trace.zip", 100)])
    assert fails(run)["rc"] == 1
    head, tail = failure_text().split(MARKER)
    assert len(tail) > fix.FAILURE_PROMPT_CAP and "0 of 3" not in tail
    for needle in ("[chromium] › e2e/progress.spec.ts:42:5 › shows the progress", "Error: expect(locator).toBeVisible() failed",
                   "Locator: getByText('0 of 3')", "Error: element(s) not found"):
        assert needle in head
    copied = Path(env_ctx()) / f"pr-{PR}-verify-artifacts" / "t1" / "error-context.md"
    assert f"error-context.md: {copied}" in head and copied.read_text() == "# Page snapshot"
    assert "t1/trace.zip" in head and "[WebServer]" not in head
    prompt = run.prompts[0]
    block = prompt.split("<failure>")[1].split("</failure>")[0]
    assert "Locator: getByText('0 of 3')" in block and "e2e/progress.spec.ts:42:5" in block
    assert str(log_copy()) in block and str(log_copy()) in head
    assert str(log_copy()) in failure_text() and "with `rg` or `grep`" in prompt


def test_jest_and_go_failures_get_their_entries(run, real_verify):
    real_verify("FAIL src/a.test.ts\n  ● cart › adds an item\n\n    expect(received).toBe(expected)\n\n    Expected: 3\n"
                "    Received: 2\n\n--- FAIL: TestSum (0.00s)\n    sum_test.go:12: got 4, want 5\nFAIL\n")
    fails(run)
    head = head_of_failure()
    for needle in ("FAIL src/a.test.ts", "● cart › adds an item", "Expected: 3", "Received: 2", "--- FAIL: TestSum",
                   "sum_test.go:12: got 4, want 5"):
        assert needle in head


def test_a_compile_error_is_reported_in_front_of_the_tail(run, real_verify):
    real_verify("building...\nsrc/main.ts(3,5): error TS2322: Type 'string' is not assignable to type 'number'.\nnpm ERR! code 1\n")
    fails(run)
    assert "error TS2322" in head_of_failure()


def test_a_playwright_failure_with_no_artifacts_says_so(run, real_verify):
    real_verify(PLAYWRIGHT_FAILURE)
    fails(run)
    head = head_of_failure()
    assert "Artifacts: none" in head and "Test output kept in" not in head


def test_an_unrecognised_log_gets_the_notice_and_todays_text(run, real_verify):
    real_verify("all good here\nbut exit 1\n")
    out = fails(run)
    text = failure_text()
    assert out["rc"] == 1 and "no failed test or error line was recognised" in text
    assert text.index("Verification failed") < text.index("recognised") < text.index(MARKER)
    assert text.rstrip().endswith("but exit 1")


def test_a_parser_that_raises_gets_the_notice_and_still_fails(run, real_verify, monkeypatch):
    real_verify(PLAYWRIGHT_FAILURE)

    def boom(text):
        raise RuntimeError("bad parse")
    monkeypatch.setattr(verify_report, "parse", boom)
    out = fails(run)
    text = failure_text()
    assert out["rc"] == 1 and "report parser failed" in text
    assert text.index("Verification failed") < text.index("report parser failed") < text.index(MARKER)
    assert text.rstrip().endswith("› shows the progress")


def test_the_copies_go_when_the_run_passes(run, real_verify):
    real_verify(PLAYWRIGHT_FAILURE, [("t1/error-context.md", "x")], passes_after=1)
    run.agent({"commit": True})
    assert run.verify()["rc"] == 0
    assert not log_copy().exists() and not (Path(env_ctx()) / f"pr-{PR}-verify-artifacts").exists()
    assert not (Path(env_ctx()) / f"pr-{PR}-verify-failure.txt").exists()


def test_a_small_log_is_copied_whole_and_a_huge_one_is_cut_with_a_first_line(run, real_verify):
    real_verify(PLAYWRIGHT_FAILURE)
    fails(run)
    assert log_copy().read_text() == PLAYWRIGHT_FAILURE
    big = "[WebServer] " + "y" * 99 + "\n"
    log = big * (verify_report.LOG_COPY_CAP // len(big) + 1000) + PLAYWRIGHT_FAILURE
    real_verify(log)
    fails(run)
    first, rest = log_copy().read_bytes().split(b"\n", 1)
    full = re.search(r"full log: (\S+?)\)", failure_text()).group(1)
    cut = len(log.encode()) - verify_report.LOG_COPY_CAP
    assert f"first {cut} bytes cut" in first.decode() and full in first.decode()
    assert rest == log.encode()[-verify_report.LOG_COPY_CAP:]
    assert "Locator: getByText('0 of 3')" in failure_text()


def test_a_large_error_context_is_not_copied_and_keeps_its_original_path(run, real_verify):
    real_verify(PLAYWRIGHT_FAILURE, [("t1/error-context.md", verify_report.ARTIFACT_COPY_CAP + 1)])
    fails(run)
    head = head_of_failure()
    original = re.search(r"Test output kept in (\S+)", failure_text()).group(1)
    assert "not copied" in head and f"{original}/t1/error-context.md" in head
    assert not (Path(env_ctx()) / f"pr-{PR}-verify-artifacts" / "t1" / "error-context.md").exists()


def test_a_later_failure_without_artifacts_drops_the_earlier_copy(tmp_path):
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    kept = tmp_path / "kept"
    (kept / "t1").mkdir(parents=True)
    (kept / "t1" / "error-context.md").write_text("# Page snapshot")
    log = tmp_path / "a.log"
    log.write_text(PLAYWRIGHT_FAILURE)
    first = verify_report.augment(f"Verification failed (full log: {log}).\nTest output kept in {kept}\n{MARKER}\nx", ctx, "pr", 1)
    copied = verify_report.artifacts_copy_dir(ctx, "pr", 1)
    assert (copied / "t1" / "error-context.md").exists() and str(copied) in first
    log.write_text("src/main.ts(3,5): error TS2322: bad\n")
    later = verify_report.augment(f"Verification failed (full log: {log}).\n{MARKER}\nx", ctx, "pr", 1)
    assert not copied.exists() and "Artifacts: none" in later


def test_a_log_that_cannot_be_copied_is_said_in_the_failure_text(run, real_verify, monkeypatch):
    real_verify(PLAYWRIGHT_FAILURE)

    def broken(log, dest):
        raise OSError("disk full")
    monkeypatch.setattr(verify_report, "_copy_log", broken)
    out = fails(run)
    assert out["rc"] == 1 and "could not be copied" in failure_text() and "disk full" in failure_text()


def test_the_prompt_cuts_only_the_tail():
    head = "Verification failed (exit 1, 3s; full log: /l).\nFailure report:\nthe locator\n"
    text = head + "Last 200 lines:\n" + "x" * fix.FAILURE_PROMPT_CAP + "\nthe error"
    excerpt = fix.failure_excerpt(text)
    assert excerpt.startswith(head + "Last 200 lines:\n") and excerpt.endswith("\nthe error")
    assert "tail cut" in excerpt and len(excerpt) < fix.FAILURE_PROMPT_CAP + 200
    assert "x" * fix.FAILURE_PROMPT_CAP not in excerpt


def test_recovery_keeps_the_report_and_drops_the_tail():
    text = f"Verification failed (exit 1, 3s; full log: /l).\nFailure report:\n● cart › adds\n{MARKER}\nsecret log"
    status = recovery.verify_status(repairs_used=1, max_repairs=2, failure=text)
    assert "● cart › adds" in status and "secret log" not in status


def test_the_fixers_add_dirs_are_unchanged(run, real_verify, monkeypatch):
    """The copies live in the context directory; no adapter gets the log directory or VERIFY_ARTIFACTS."""
    real_verify(PLAYWRIGHT_FAILURE, [("t1/error-context.md", "x")])
    envs, stub = [], fix.dispatch.dispatch

    def spy(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **extra):
        envs.append(env)
        return stub(vendor, role, prompt, tag, cwd, settings, output, env, hooks, **extra)
    monkeypatch.setattr(fix.dispatch, "dispatch", spy)
    fails(run)
    env = envs[0]
    route = SimpleNamespace(model="", effort="", subagent_model="")
    settings = SimpleNamespace(max_minutes=1, fallback_models=[])
    ctx, logs = str(env.dirs.ctx), str(env.dirs.logs)
    claude = claude_cli.configure("fix", route, settings, env)[3]
    agy = agy_cli.configure("fix", route, settings, env)[3]
    codex = codex_cli.configure("fix", route, settings, env)[3]
    assert claude["context_dir"] == ctx and agy["add_dirs"] == [ctx] and codex["add_dirs"] == list(map(str, env.caches))
    for options in (claude, agy, codex):
        assert logs not in str(options) and "artifacts" not in str(options)


def jscpd_log(new_at=66, total=600):
    """jscpd's console report: baseline clones with one [NEW] clone near the top, the ERROR line last."""
    lines = [f"Clone found (python)\n - baton/old{i}.py [1:1 - 9:9]\n   baton/older{i}.py [1:1 - 9:9]" for i in range(total // 3)]
    lines.insert(new_at // 3, "Clone found (python) [NEW]\n - baton/added.py [10:1 - 40:2] (30 lines, 200 tokens)\n   baton/other.py [3:1 - 33:2]")
    return "\n".join(lines) + "\nFound 201 clones (1 new).\nERROR: jscpd found 1 new clones\n"


def test_parse_keeps_a_jscpd_new_clone_far_from_the_end_and_marks_the_omitted_ranges():
    [report] = verify_report.parse(jscpd_log())
    assert "Clone found (python) [NEW]" in report and "baton/added.py [10:1 - 40:2]" in report
    assert "baton/other.py [3:1 - 33:2]" in report and "ERROR: jscpd found 1 new clones" in report
    assert re.search(r"\[… \d+ lines omitted …\]", report) and "old100.py" not in report
    assert len(report) < verify_report.REPORT_CAP


def test_parse_keeps_every_marker_in_log_order_within_the_cap():
    log = "".join(f"line {i}\n" + (f"error TS{i}: bad\n" if i % 7 == 0 else "") for i in range(3000))
    [report] = verify_report.parse(log)
    assert report.index("error TS0:") < report.index("error TS7:") and "omitted" in report
    assert len(report) < verify_report.REPORT_CAP and report.count("\n") < 80


def test_parse_leaves_playwright_jest_and_go_entries_alone():
    entries = verify_report.parse("ok\n[NEW] noise\n" + PLAYWRIGHT_FAILURE)
    assert len(entries) == 1 and entries[0].lstrip().startswith("1) [chromium]") and "[NEW]" not in entries[0]
    assert verify_report.parse("--- FAIL: TestSum (0.00s)\n    sum_test.go:12: no\nFAIL\n") == ["--- FAIL: TestSum (0.00s)\n    sum_test.go:12: no"]


def test_a_jscpd_failure_reaches_the_prompt_with_the_clone_location(run, real_verify):
    real_verify(jscpd_log())
    fails(run)
    block = run.prompts[0].split("<failure>")[1].split("</failure>")[0]
    assert "baton/added.py [10:1 - 40:2]" in block and str(log_copy()) in block and "omitted" in block
    assert "baton/added.py" not in failure_text().split(MARKER)[1]


def test_a_jscpd_failure_is_in_the_posted_note(run, real_verify):
    real_verify(jscpd_log())
    run.agent({"commit": True}, {"commit": True}, {"commit": True})
    run.fix()
    comment = next(c for c in run.comments() if c.startswith("<!-- baton-verify-failed -->"))
    assert "baton/added.py [10:1 - 40:2]" in comment and str(log_copy()) in comment
