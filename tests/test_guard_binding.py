"""#516 item 3: the guard is the running code's own guard, and the shipped hooks fail closed."""
import io
import json
import os
from pathlib import Path
import subprocess
import types

import pytest

from baton import dispatch
from test_dispatch import runner  # noqa: F401  (fixture)

CODE_ROOT = Path(dispatch.__file__).resolve().parents[1]
SETTINGS = ("settings.json", "review-settings.json", "spec-settings.json", "scan-settings.json")
TOOL_CALL = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})


def hook_command(name):
    hooks = json.loads((CODE_ROOT / "bin" / name).read_text())["hooks"]["PreToolUse"]
    assert len(hooks) == 1 and len(hooks[0]["hooks"]) == 1
    return hooks[0]["hooks"][0]["command"]


def run_hook(name, guard=None, env=None):
    environ = {k: v for k, v in os.environ.items() if k != "BATON_GUARD"}
    if guard is not None:
        environ["BATON_GUARD"] = str(guard)
    return subprocess.run(["sh", "-c", hook_command(name)], input=TOOL_CALL, capture_output=True, text=True, env=environ)


def script(path, body, mode=0o755, shebang="#!/bin/sh"):
    path.write_text(f"{shebang}\n{body}\n")
    path.chmod(mode)
    return path


@pytest.mark.parametrize("name", SETTINGS)
def test_settings_name_no_fixed_checkout(name):
    text = (CODE_ROOT / "bin" / name).read_text()
    assert "$HOME/baton" not in text
    json.loads(text)


@pytest.mark.parametrize("name", SETTINGS)
def test_hook_fails_closed(name, tmp_path):
    missing = tmp_path / "nope"
    plain = script(tmp_path / "plain", "exit 0", mode=0o644)
    bad_shebang = script(tmp_path / "bad", "exit 0", shebang="#!/nonexistent/interp")
    crash = script(tmp_path / "crash", "exit 1")
    assert run_hook(name).returncode == 2
    assert run_hook(name, "").returncode == 2
    for guard in (missing, plain, bad_shebang, crash, tmp_path):
        r = run_hook(name, guard)
        assert r.returncode == 2, guard
        assert "baton:" in r.stderr


@pytest.mark.parametrize("name", SETTINGS)
def test_hook_passes_the_guards_output_and_stdin(name, tmp_path):
    spaced = tmp_path / "with space" / "guard.sh"
    spaced.parent.mkdir()
    script(spaced, 'cat >"$(dirname "$0")/stdin"; printf \'{"decision":"deny"}\'')
    r = run_hook(name, spaced)
    assert (r.returncode, r.stdout) == (0, '{"decision":"deny"}')
    assert (spaced.parent / "stdin").read_text() == TOOL_CALL


# --- the adapter -------------------------------------------------------------------------

STUB = """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
settings = args[args.index("--settings") + 1]
hook = json.load(open(settings))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
rc = subprocess.run(["sh", "-c", hook], input="{}", text=True, env=os.environ).returncode
open(os.environ["FAKE_DIR"] + "/stub.json", "w").write(json.dumps(
    {"settings": settings, "guard": os.environ.get("BATON_GUARD"), "cwd": os.getcwd(), "hook_rc": rc}))
print(json.dumps({"type": "result", "subtype": "success", "result": "fine\\nREVIEW: pass"}))
"""


def stub_result(runner):
    return json.loads((runner.root / "fake" / "stub.json").read_text())


@pytest.mark.parametrize("name", SETTINGS)
def test_the_adapter_binds_the_running_codes_guard(runner, monkeypatch, name):
    (runner.root / "fake" / "claude").write_text(STUB)
    monkeypatch.setenv("BATON_GUARD", "/elsewhere/guard.sh")
    out = runner.run(settings=str(CODE_ROOT / "bin" / name))
    assert out["outcome"] == "REVIEW: pass"
    seen = stub_result(runner)
    assert seen["guard"] == str(CODE_ROOT / "bin" / "guard.sh")
    assert seen["settings"] == str(CODE_ROOT / "bin" / name)
    assert seen["hook_rc"] == 0


def test_a_missing_or_unrunnable_guard_stops_the_run_before_launch(runner, monkeypatch):
    (runner.root / "fake" / "claude").write_text(STUB)
    guard = CODE_ROOT / "bin" / "guard.sh"
    monkeypatch.setattr("baton.claude_cli.code_root", lambda: runner.root / "empty", raising=False)
    out = runner.run(settings=str(CODE_ROOT / "bin" / "settings.json"))
    assert not (runner.root / "fake" / "stub.json").exists()
    assert out["status"] != "success" and guard.exists()


def test_settings_resolve_once_in_the_runners_directory(runner, monkeypatch, tmp_path):
    (runner.root / "fake" / "claude").write_text(STUB)
    decoy = runner.worktree / "bin"
    decoy.mkdir()
    (decoy / "settings.json").write_text((CODE_ROOT / "bin" / "settings.json").read_text())
    script(decoy / "guard.sh", f"touch {tmp_path}/decoy-ran")
    monkeypatch.chdir(CODE_ROOT)
    out = runner.run(settings="bin/settings.json")
    assert out["outcome"] == "REVIEW: pass"
    assert stub_result(runner)["settings"] == str(CODE_ROOT / "bin" / "settings.json")
    assert not (tmp_path / "decoy-ran").exists()


def test_empty_or_missing_settings_fail_without_launching(runner):
    (runner.root / "fake" / "claude").write_text(STUB)
    for settings in ("", "/no/such/settings.json"):
        out = runner.run(settings=settings)
        assert out["status"] != "success"
    assert not (runner.root / "fake" / "stub.json").exists()


def test_installed_layout_accepts_only_the_releases_own_settings(runner, monkeypatch, tmp_path):
    (runner.root / "fake" / "claude").write_text(STUB)
    monkeypatch.setenv("BATON_RELEASE", str(CODE_ROOT))
    other = tmp_path / "other-release" / "bin"
    other.mkdir(parents=True)
    (other / "settings.json").write_text((CODE_ROOT / "bin" / "settings.json").read_text())
    for outside in (other / "settings.json", tmp_path / "x.json"):
        (tmp_path / "x.json").write_text("{}")
        out = runner.run(settings=str(outside))
        assert out["status"] != "success"
    assert not (runner.root / "fake" / "stub.json").exists()
    assert runner.run(settings=str(CODE_ROOT / "bin" / "settings.json"))["outcome"] == "REVIEW: pass"


def test_checkout_layout_accepts_outside_settings_with_the_own_guard(runner, monkeypatch, tmp_path):
    (runner.root / "fake" / "claude").write_text(STUB)
    monkeypatch.delenv("BATON_RELEASE", raising=False)
    custom = tmp_path / "custom.json"
    custom.write_text((CODE_ROOT / "bin" / "settings.json").read_text())
    assert runner.run(settings=str(custom))["outcome"] == "REVIEW: pass"
    assert stub_result(runner)["guard"] == str(CODE_ROOT / "bin" / "guard.sh")


def test_dispatch_main_defaults_to_the_self_dir_settings(runner, monkeypatch):
    self_dir = runner.root / "bin"
    monkeypatch.setattr("sys.stdin", io.StringIO("p"))
    seen = {}
    monkeypatch.setattr(dispatch, "dispatch", lambda *a, **k: seen.update(settings=a[5]) or {"rc": 0})
    paths = types.SimpleNamespace(self_dir=self_dir)
    monkeypatch.setattr(dispatch.session, "resolve", lambda *a: types.SimpleNamespace(
        config=types.SimpleNamespace(paths=paths)))
    dispatch.main(["--vendor", "claude", "--role", "review", "--tag", "t", "--cwd", str(runner.worktree)])
    assert seen["settings"] == str(self_dir / "settings.json")
    dispatch.main(["--vendor", "claude", "--role", "review", "--tag", "t", "--cwd", str(runner.worktree),
                   "--settings", "/x.json"])
    assert seen["settings"] == "/x.json"
