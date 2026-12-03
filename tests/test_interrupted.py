"""#435: dispatch tells an interrupted run (the CLI ended without a RESULT/SPEC line) from a
failed one, and a step's same-vendor second attempt is shared between the denial retry and
the recovery. Driven through the real dispatch.dispatch with a fake adapter."""
import json
import time

import pytest

from baton import agents, claude_cli, common
from test_dispatch import runner  # noqa: F401  (fixture)
from test_agents import CODEX_STREAM, claude_stream, cursor_stream, env  # noqa: F401


class Fake:
    """Delegates to a real adapter; run() plays back scripted Runs and records the requests."""

    def __init__(self, base, runs, fallback="", busy_rerun=None, work_started=False):
        self._base, self.runs, self.requests = base, list(runs), []
        self.fallback = fallback
        self.work = work_started
        if busy_rerun is not None:
            self.BUSY_RERUN = busy_rerun

    def __getattr__(self, name):
        return getattr(self._base, name)

    def configure(self, role, route, settings, env):
        model, minutes, suffix, options = self._base.configure(role, route, settings, env)
        if self.fallback:
            options = {**options, "fallback_models": self.fallback}
        return model, minutes, suffix, options

    def work_started(self, text):
        return self.work

    def run(self, req):
        self.requests.append(req)
        run, log = self.runs.pop(0)
        req.log.write_text(log)
        return run


def install(monkeypatch, vendor, runs, **options):
    base = agents.ADAPTERS[vendor]
    fake = Fake(base, runs, **options)
    monkeypatch.setitem(agents.ADAPTERS, vendor, fake)
    return fake


def cut_off(**fields):
    return (common.Run(1, "RESULT: failed rc=1 (log x)", "", **fields), "")


def with_result(line="RESULT: failed tests broke", **fields):
    return (common.Run(0 if line == "RESULT: ready" else 1, line, line, **fields), "")


def busy_run():
    return (common.Run(1, "RESULT: failed rc=1", "", no_result_line=True), "overloaded_error: at capacity\n")


def dev(runner, **options):  # noqa: F811
    return runner.run(vendor="claude", role="dev", **options)


def test_a_cut_off_run_of_a_recovering_caller_is_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"], len(fake.requests)) == ("failure", True, 1)


def test_a_caller_that_did_not_ask_gets_interrupted_false(runner, monkeypatch):
    install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    assert dev(runner)["interrupted"] is False


def test_a_run_with_its_own_result_line_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [with_result()])
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def test_a_success_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(0, "RESULT: ready", "RESULT: ready"), "")])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"]) == ("success", False)


def test_a_quota_stop_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(1, "RESULT: failed rc=1", "", no_result_line=True),
                                     '{"type":"error","error":"usage limit reached, resets in 2 hours"}\n')])
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], out["interrupted"]) == (75, False)


def test_a_timeout_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(124, "RESULT: failed rc=124", "", no_result_line=True), "")])
    out = dev(runner, recover_interrupt=True)
    assert out["interrupted"] is False


def test_a_claude_budget_stop_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(1, "RESULT: failed budget $4 exceeded (log x)", "",
                                                no_result_line=True), "")])
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def test_an_adapter_exception_is_not_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"], len(fake.requests)) == ("failure", False, 1)


def test_git_control_tampering_is_not_interrupted(runner, monkeypatch):
    hooks = runner.worktree / ".git" / "hooks"

    class Tamper(Fake):
        def run(self, req):
            (hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
            return super().run(req)

    fake = Tamper(claude_cli, [cut_off(no_result_line=True)])
    monkeypatch.setitem(agents.ADAPTERS, "claude", fake)
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def flags(out):
    return (out["interrupted"], out["denial_retried"])


def test_an_admission_failure_is_not_interrupted(runner):
    assert flags(runner.run(vendor="nope", recover_interrupt=True)) == (False, False)


def test_a_vendor_cooldown_defers_with_both_flags_false(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    (runner.state_dir / "claude-cooldown-until").write_text("1999999999\n")
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], flags(out), len(fake.requests)) == (75, (False, False), 0)


def test_maintenance_defers_with_both_flags_false(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    (runner.state_dir / "maintenance").write_text(
        json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], flags(out), len(fake.requests)) == (75, (False, False), 0)


def test_a_failed_preflight_is_not_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    monkeypatch.setattr(agents, "preflight", lambda *_: "RESULT: failed claude is logged out")
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out), len(fake.requests)) == ("auth", (False, False), 0)


def test_a_cli_that_never_launched_is_not_interrupted(runner, monkeypatch):
    log = f"{common.CANNOT_START} claude: No such file or directory\n"
    fake = install(monkeypatch, "claude", [(common.Run(127, "RESULT: failed rc=127", "", no_result_line=True), log)])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out), len(fake.requests)) == ("failure", (False, False), 1)


@pytest.mark.parametrize("rc", [126, 127])
@pytest.mark.parametrize("denial_first", [False, True])
def test_timeout_vendor_launch_failure_does_not_spend_an_attempt(runner, monkeypatch, rc, denial_first):
    # The wrapper emits the same diagnostic whether exec failed with EACCES or ENOENT.
    timeout = runner.root / "fake" / "timeout"
    timeout.write_text(
        f"#!/bin/sh\necho \"timeout: failed to run command 'claude': exec failed\" >&2\nexit {rc}\n")
    if denial_first:
        def run_with_denial_first(req):
            monkeypatch.setattr(claude_cli, "run", original)
            return with_result(denial=["rm x"])[0]

        original = claude_cli.run
        monkeypatch.setattr(claude_cli, "run", run_with_denial_first)
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out)) == ("failure", (False, False))


@pytest.mark.parametrize("rc", [126, 127])
def test_rc_alone_does_not_make_an_exited_cli_a_launch_failure(runner, rc):
    runner.plan(claude={"rc": rc})
    out = dev(runner, recover_interrupt=True)
    assert out["interrupted"]


def test_a_denial_retry_that_stops_at_the_preflight_is_not_reported_as_retried(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result("RESULT: failed x", denial=["rm x"])])
    answers = iter([None, None, "RESULT: failed claude is logged out"])
    monkeypatch.setattr(agents, "preflight", lambda *_: next(answers))
    out = dev(runner)
    assert (out["status"], flags(out), len(fake.requests)) == ("auth", (False, False), 1)


def test_a_denial_retry_whose_cli_cannot_start_is_not_reported_as_retried(runner, monkeypatch):
    log = f"{common.CANNOT_START} claude: No such file or directory\n"
    fake = install(monkeypatch, "claude", [with_result("RESULT: failed x", denial=["rm x"]),
                                           (common.Run(127, "RESULT: failed rc=127", ""), log)])
    out = dev(runner)
    assert (out["denial_retried"], len(fake.requests)) == (False, 2)


def test_an_interrupted_run_with_denial_metadata_gets_no_denial_retry(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True, denial=["rm -rf x"]),
                                           with_result()])
    out = dev(runner, recover_interrupt=True)
    assert (out["interrupted"], out["denial_retried"], len(fake.requests)) == (True, False, 1)


def test_a_denial_retry_is_reported_and_an_interrupted_retry_is_flagged(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result("RESULT: ready", denial=["rm x"]),
                                           cut_off(no_result_line=True)])
    out = dev(runner, recover_interrupt=True)
    assert (out["denial_retried"], out["interrupted"], len(fake.requests)) == (True, True, 2)


def test_a_denial_retry_still_runs_for_a_first_run_without_recovery(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result(denial=["x"]), with_result()])
    out = dev(runner)
    assert (out["denial_retried"], len(fake.requests)) == (True, 2)


@pytest.mark.parametrize("flags", [{"recovery": "resume"}, {"recovery": "redo"}, {"attempt_spent": True}])
def test_a_second_attempt_gets_no_denial_retry(runner, monkeypatch, flags):
    fake = install(monkeypatch, "claude", [with_result(denial=["x"]), with_result()])
    out = dev(runner, recover_interrupt=True, **flags)
    assert (out["denial_retried"], len(fake.requests)) == (False, 1)


def test_attempt_spent_strips_the_fallback_model(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result()], fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", attempt_spent=True, recover_interrupt=True)
    assert (out["rc"], len(fake.requests), fake.requests[0].fallback_models) == (75, 1, "")


def test_a_busy_resume_starts_one_cli_and_defers(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result()], fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recovery="resume")
    assert (out["rc"], len(fake.requests), fake.requests[0].fallback_models) == (75, 1, "")


def test_a_first_busy_run_still_falls_back(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result("RESULT: ready")], fallback="gpt-fallback",
                   busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recover_interrupt=True)
    assert (out["rc"], len(fake.requests)) == (0, 2)
    assert fake.requests[1].model == "gpt-fallback"


def test_the_denial_retry_of_a_recovering_request_carries_no_fallback(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [with_result("RESULT: failed x", denial=["d"]), busy_run()],
                   fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recover_interrupt=True)
    assert (out["denial_retried"], out["rc"], len(fake.requests)) == (True, 75, 2)
    assert fake.requests[1].fallback_models == ""


def test_claude_reports_a_missing_result_line(env):
    env.plan(stream=claude_stream("half way"), rc=1)
    assert env.run("claude", "dev").no_result_line is True
    env.plan(stream=claude_stream("done\nRESULT: ready"))
    assert env.run("claude", "dev").no_result_line is False


@pytest.mark.parametrize("final", ["I never reached RESULT: ready", "REVIEW: pass", "VERDICT: fine", ""])
def test_prose_or_an_unrelated_verdict_is_not_a_result_line(env, final):
    env.plan(stream=CODEX_STREAM, last=final, rc=1)
    assert env.run("codex", "dev").no_result_line is True


@pytest.mark.parametrize("final", ["RESULT: failed tests broke", "work\nSPEC: ready", "  RESULT: ready"])
def test_a_result_or_spec_line_is_a_result_line(env, final):
    env.plan(stream=CODEX_STREAM, last=final)
    assert env.run("codex", "dev").no_result_line is False


def test_cursor_reports_a_missing_result_line(env):
    env.plan(stream=cursor_stream("half way"), rc=1)
    assert env.run("cursor", "dev").no_result_line is True
    env.plan(stream=cursor_stream("done\nRESULT: ready"))
    assert env.run("cursor", "dev").no_result_line is False


def test_codex_reports_a_missing_result_line_despite_its_dirty_tree_rewrite(env):
    env.plan(stream=CODEX_STREAM, last="half way", dirty=True)
    r = env.run("codex", "dev")
    assert r.outcome.startswith("RESULT: failed Codex left uncommitted changes")
    assert r.no_result_line is True
    env.plan(stream=CODEX_STREAM, last="RESULT: failed tests broke")
    assert env.run("codex", "dev").no_result_line is False
