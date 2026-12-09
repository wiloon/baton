"""The quota probe's capture is temporary (#599): one summary per attempt, raw output kept only for an
expired login or a failed probe, and telemetry reads the capture before it is discarded."""
import contextlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from baton import session, settle
from conftest import after_midnight, runner_log
from test_settle import log, probe_cli  # noqa: F401  the stub CLI harness of the probe tests

WINDOW = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
    "five_hour": {"utilization": 0.1, "resetsAt": 1793027400}}}}) + "\n"


@pytest.fixture
def ended(monkeypatch):
    """What telemetry's end hook saw of the capture, read while the file still existed."""
    seen = []

    class Hooks:
        def begin(self, *args, **kwargs):
            return SimpleNamespace(run_id="r1")

        def end(self, run, status, path):
            seen.append((status, path, Path(path).read_text() if Path(path).exists() else None))
    monkeypatch.setattr(settle.telemetry, "from_env", lambda *a, **k: Hooks())
    return seen


def summaries(tmp_path, vendor="claude"):
    return [line for line in log(tmp_path) if line.startswith(f"quota probe {vendor}")]


def test_a_successful_probe_summarises_once_hands_its_capture_to_telemetry_and_keeps_no_file(
        gh, tmp_path, probe_cli, monkeypatch, ended):
    monkeypatch.setenv("FAKE_OUT", WINDOW)
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "m")
    [line] = summaries(tmp_path)
    assert re.fullmatch(r"quota probe claude: authenticated windows=five_hour duration=\d+(\.\d+)?s", line), line
    assert [(status, text) for status, _, text in ended] == [("success", WINDOW)]
    assert not Path(ended[0][1]).exists()
    assert not list((tmp_path / "logs").glob("*quota-probe*"))
    assert json.loads((tmp_path / "state" / "quota-claude.json").read_text())["windows"]["five_hour"]["used"] == 0.1


def test_a_probe_that_finishes_after_midnight_is_found_through_the_helper(
        gh, tmp_path, probe_cli, monkeypatch, ended):
    after_midnight(monkeypatch)
    monkeypatch.setenv("FAKE_OUT", WINDOW)
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "m")
    assert "quota probe claude: authenticated" in runner_log(tmp_path / "logs")
    [line] = summaries(tmp_path)
    assert line.startswith("quota probe claude: authenticated")


def test_the_saved_telemetry_run_of_a_successful_probe_carries_usage_and_the_actual_model_from_the_capture(
        gh, tmp_path, probe_cli, monkeypatch):
    """Telemetry's real end path (bin/telemetry.py) reads the capture before the probe discards it."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "telemetry-enabled").touch()
    monkeypatch.setenv("FAKE_OUT", "\n".join([
        json.dumps({"type": "system", "subtype": "init", "model": "claude-probe-1"}),
        json.dumps({"type": "result", "usage": {"input_tokens": 11, "cache_read_input_tokens": 5,
                                                 "cache_creation_input_tokens": 3, "output_tokens": 7}}),
        WINDOW]))
    selfdir = session.resolve().config.paths.self_dir      # the test configuration's own bin/: link the real one
    with contextlib.suppress(FileExistsError):                  # parallel workers share it
        selfdir.symlink_to(Path(__file__).resolve().parents[1] / "bin")
    settle.probe(str(state), str(tmp_path / "logs"), "claude", "m")
    [saved] = [json.loads(path.read_text()) for path in (state / "telemetry" / "runs").glob("*.json")]
    assert saved["status"] == "success" and saved["usage_state"] == "complete"
    assert (saved["input_tokens"], saved["cache_read_tokens"], saved["cache_write_tokens"], saved["output_tokens"]) == (11, 5, 3, 7)
    assert saved["actual_model"] == "claude-probe-1"
    assert not list((tmp_path / "logs").glob("*quota-probe*"))


@pytest.mark.parametrize("out, rc, result", [
    ("Failed to authenticate: OAuth session expired\n", 1, "auth_expired"),
    ("boom\n", 1, "probe_failed"),
])
def test_a_failed_probe_keeps_its_raw_output_as_a_top_level_probe_log(
        gh, tmp_path, probe_cli, monkeypatch, ended, out, rc, result):
    monkeypatch.setenv("FAKE_OUT", out)
    monkeypatch.setenv("FAKE_RC", str(rc))
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "m")
    [kept] = (tmp_path / "logs").glob("*-quota-probe-claude.jsonl")
    assert kept.read_text() == out and ended[0][2] == out
    [line] = summaries(tmp_path)
    assert line.startswith(f"quota probe claude: {result} windows=none duration=") and line.endswith(f" log={kept}")
    assert json.loads((tmp_path / "state" / "credential-claude.json").read_text())["result"] == result


def test_a_probe_that_cannot_start_its_cli_is_a_failure_with_the_reason_kept(
        gh, tmp_path, probe_cli, monkeypatch, ended):
    (probe_cli.parent / "stubs" / "timeout").unlink()      # the probe's `timeout` wrapper is gone: the start fails
    monkeypatch.setenv("PATH", str(probe_cli.parent / "stubs"))
    settle.probe(str(tmp_path / "state"), str(tmp_path / "logs"), "claude", "m")
    [kept] = (tmp_path / "logs").glob("*-quota-probe-claude.jsonl")
    assert "cannot start" in kept.read_text()
    [line] = summaries(tmp_path)
    assert "probe_failed" in line
