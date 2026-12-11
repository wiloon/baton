"""The PreToolUse hook that limits a grok screenshot run's reads (ADR 0005, #660): the script baton writes,
fed events on stdin the way grok sends them."""
import json
import subprocess

import pytest

from baton import grok_cli


@pytest.fixture
def hook(tmp_path):
    worktree, shots = tmp_path / "wt", tmp_path / "shots"
    context, project = tmp_path / "ctx" / "pr-1-context.md", tmp_path / "project"
    for directory in (worktree, shots, context.parent, project, tmp_path / "outside"):
        directory.mkdir()
    (worktree / "a.txt").write_text("a")
    (shots / "shot.png").write_text("png")
    context.write_text("context")
    (tmp_path / "outside" / "secret.txt").write_text("secret")
    (worktree / "link").symlink_to(tmp_path / "outside" / "secret.txt")
    (worktree / "linkdir").symlink_to(tmp_path / "outside")
    grok_cli.write_screenshot_hook(project, str(worktree), str(shots), str(context))
    handler = json.loads((project / ".grok" / "hooks" / "screenshot-paths.json").read_text())[
        "hooks"]["PreToolUse"][0]["hooks"][0]

    def call(raw):
        done = subprocess.run([handler["command"], *handler.get("args", [])], input=raw, text=True,
                              capture_output=True, cwd=project)
        return done.returncode, done.stderr

    def event(tool, path=None, key="path", **extra):
        tool_input = {} if path is None else {key: str(path)}
        return call(json.dumps({"hookEventName": "pre_tool_use", "toolName": tool, "toolInput": tool_input,
                                "toolInputTruncated": False, "cwd": str(project), **extra}))

    event.raw, event.root = call, tmp_path
    return event


@pytest.mark.parametrize("tool, where, key", [
    ("read_file", "wt/a.txt", "file_path"), ("read_file", "wt/a.txt", "path"), ("Read", "wt/a.txt", "file_path"),
    ("read_file", "shots/shot.png", "file_path"), ("read_file", "ctx/pr-1-context.md", "file_path"),
    ("list_dir", "wt", "path"), ("grep", "wt", "path"), ("list_dir", "shots", "path"), ("Glob", "wt", "path"),
])
def test_the_hook_allows_reads_of_the_worktree_the_shots_and_the_context_file(hook, tool, where, key):
    assert hook(tool, hook.root / where, key=key)[0] == 0


@pytest.mark.parametrize("tool, where", [
    ("read_file", "outside/secret.txt"), ("read_file", "wt/../outside/secret.txt"), ("read_file", "wt/link"),
    ("list_dir", "wt/linkdir"), ("grep", "outside"), ("read_file", "ctx/other.md"), ("list_dir", "ctx"),
    ("read_file", "wt-evil/a.txt"),
])
def test_the_hook_denies_reads_outside_the_allowed_paths(hook, tool, where):
    code, reason = hook(tool, hook.root / where, key="file_path")
    assert code == 2 and reason.strip()


def test_the_hook_denies_a_call_with_no_path(hook):
    assert hook("read_file")[0] == 2


def test_the_hook_denies_an_unknown_tool(hook):
    assert hook("run_terminal_command", hook.root / "wt" / "a.txt")[0] == 2


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"toolName": "read_file"}', '{"toolName": "read_file", "toolInput": 3}'])
def test_the_hook_denies_unparsable_input(hook, raw):
    assert hook.raw(raw)[0] == 2


def test_the_hook_denies_a_truncated_tool_input(hook):
    raw = json.dumps({"toolName": "read_file", "toolInput": {"file_path": str(hook.root / "wt" / "a.txt")},
                      "toolInputTruncated": True})
    assert hook.raw(raw)[0] == 2
