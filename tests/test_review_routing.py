"""The review step: capability routing (#113) and same-vendor review as the last resort (#221).

Split from tests/test_review.py (#897); the shared fixtures and helpers stay there.
"""

from dataclasses import replace
import json
import os
from pathlib import Path
import sys

import pytest

from baton import agents, handoff, review, session, vendors
from baton.config import load
from baton.dispatch import dispatch as dispatch_run
from baton.common import changed
from conftest import sh, without_tier_tables
from test_review import BIN, PR, admit_stub, advised, loop, screen_run, shoot, wrote  # noqa: F401  (fixtures)


def test_adapters_declare_review_capabilities():
    expected = {
        "claude": ("review-prompt.md", "artifact", "diff_size", "write", False),
        "codex": ("codex-review-prompt.md", "artifact", "direct", "final_message", False),
        "grok": ("grok-review-prompt.md", "reply", "none", "final_message", True),
        "agy": ("agy-review-prompt.md", "reply", "none", "", True),
        "stub": ("stub-review-prompt.md", "reply", "none", "", True),
    }
    for vendor, (template, delivery, skill, shots, pin) in expected.items():
        adapter = agents.ADAPTERS[vendor]
        assert adapter.REVIEW_TEMPLATE == template
        assert adapter.REVIEW_DELIVERY == delivery
        assert adapter.REVIEW_SKILL_POLICY == skill
        assert adapter.SCREENSHOT_DELIVERY == shots
        assert adapter.CONTINUITY_PIN is pin


def test_stub_reply_review_posts_baton_review_by_stub(loop, monkeypatch):
    admit_stub(loop, monkeypatch)
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    loop.reviews[:] = ["pass"]

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        loop.agents.append({"vendor": vendor, "role": role, "tag": tag, "prompt": prompt})
        assert vendor == "stub" and role == "review"
        assert "running unattended as a **read-only code reviewer**" in prompt
        assert not output
        return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                "reply": "stub review findings\nREVIEW: pass", "model": "stub-1", "defer": ""}

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    assert loop.run(fixer="pool", reviewer="stub") == 0
    assert loop.comments()[0].startswith("<!-- baton-review round=1 by=stub model=stub-1 -->\nstub review findings")
    assert any(a["tag"] == f"pr-{PR}-stub-review-1" for a in loop.agents)


@pytest.mark.parametrize("actual_model", ["unknown", "stub-1"])
def test_same_vendor_reply_review_checks_and_reports_actual_model(loop, monkeypatch, actual_model):
    env = admit_stub(loop, monkeypatch)
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    monkeypatch.setattr(agents.ADAPTERS["stub"], "SAME_VENDOR_REVIEW", True)
    vendors.record_author(loop.env["STATE"], PR, "stub")
    vendors.record_author_model(loop.env["STATE"], PR, "stub", "stub-1")

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                "reply": "stub review findings\nREVIEW: pass", "model": actual_model, "defer": ""}

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    rv = review.Review(env, review.telemetry.from_env(env, issue="297", pr=PR), PR, loop.wt, "297", "")
    assert rv.run_review(1, "", "stub") == "REVIEW: pass"
    assert loop.comments()[0].startswith(f"<!-- baton-review round=1 by=stub model={actual_model} -->\n"
                                         f"Review mode: same-model-fresh-context (stub/{actual_model}).\n\n")


@pytest.mark.parametrize("tier, owner_paths, ran_tier", [
    ("standard", [], "standard"),
    ("light", [], "light"),
    ("light", ["bin/guard.sh"], "standard"),   # the PR changes an owner-review path (#746)
    ("light", None, "standard"),               # its file list can't be read
])
def test_run_review_judges_the_review_tiers_model(loop, monkeypatch, tmp_path, tier, owner_paths, ran_tier):
    """#237, #221: a light review tier on the model that wrote the PR gives way to a distinct one.
    #746: the PR's own changed paths floor a light review at standard, for selection and dispatch."""
    from dataclasses import replace
    from baton import config, tiers
    env = session.resolve(loop.env)
    path = tmp_path / "tiered.toml"
    path.write_text(without_tier_tables(env.config.source.read_text())
                    + '\n[models.routes.review_light]\nclaude = { model = "claude_fast" }\n')
    env.config = replace(env.config, models=replace(config.load(path, home=tmp_path / "home").models,
                                                    tier_mode="live"))
    vendors.record_author(loop.env["STATE"], PR, "claude")
    vendors.record_author_model(loop.env["STATE"], PR, "claude", "claude-sonnet-5-5")
    tiers.write(env, "297", {"review": {"advised": tier, "tier": tier}})
    env.repo = replace(env.repo, owner_review_paths=("bin/guard.sh",))
    listed = []
    monkeypatch.setattr(review.pr_helpers, "owner_paths",
                        lambda repo, pr, globs, **kw: listed.append(globs) or owner_paths)
    ran = []

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        ran.append((env.runtime.tiers.get("review").tier, env.runtime.review_model))
        return {"rc": 1, "status": "failure", "outcome": "RESULT: failed stopped here", "reply": "",
                "model": "", "defer": ""}

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    rv = review.Review(env, review.telemetry.from_env(env, issue="297", pr=PR), PR, loop.wt, "297", "")
    rv.run_review(1, "", "claude")
    assert ran and {tier for tier, _ in ran} == {ran_tier}
    assert rv.env.runtime.tiers["review"].tier == ran_tier
    assert listed == ([("bin/guard.sh",)] if tier == "light" else [])   # listed only when it can matter
    if ran_tier != tier:
        assert rv.env.runtime.tiers["review"].advised == "light"
        assert rv.env.runtime.tiers["review"].floored == "standard"


STUB_AGENT = f"""#!{sys.executable}
import json, os, pathlib
for name in json.loads(os.environ.get("STUB_WRITES", "[]")):
    pathlib.Path(name).write_text("x\\n")
text = "ok\\nREVIEW: pass"
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": text}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "result": text}}))
"""


def stub_reviewer(loop, monkeypatch, writes=()):
    """A Review whose stub reviewer runs through the real dispatch, against a fake stub-agent CLI."""
    admit_stub(loop, monkeypatch)
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    bin_dir = Path(loop.env["CTX"], "stub-bin")
    bin_dir.mkdir()
    for name, text in (("stub-agent", STUB_AGENT), ("timeout", '#!/bin/sh\nshift 2\nexec "$@"\n')):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setattr(review.dispatch, "dispatch", dispatch_run)   # the real one: the loop fixture fakes it
    env = session.resolve(loop.env)
    env.tools.update(PATH=f"{bin_dir}{os.pathsep}{env.tools['PATH']}", STUB_WRITES=json.dumps(list(writes)))
    return review.Review(env, review.telemetry.from_env(env, issue="297", pr=PR), PR, loop.wt, "297", "")


def test_a_reply_reviewer_that_writes_a_file_gets_the_shared_failure_and_posts_no_verdict(loop, monkeypatch):
    head = sh(loop.wt, "git", "rev-parse", "HEAD")
    outcome = stub_reviewer(loop, monkeypatch, writes=["dirty-from-stub.txt"]).run_review(1, "", "stub")
    assert outcome.startswith("RESULT: failed") and "changed files in a read-only review: dirty-from-stub.txt" in outcome
    assert not loop.comments()
    assert not changed(loop.wt, head)
    assert not (Path(loop.wt) / "dirty-from-stub.txt").exists()


def test_an_unchanged_reply_review_on_a_dirty_worktree_proceeds_with_the_dirt_untouched(loop, monkeypatch):
    left = Path(loop.wt) / "left-by-an-earlier-step.txt"
    left.write_text("here before the review\n")
    outcome = stub_reviewer(loop, monkeypatch).run_review(1, "", "stub")
    assert not outcome.startswith("RESULT: failed"), outcome
    assert left.read_text() == "here before the review\n"


def test_a_reply_reviewer_whose_adapter_writes_a_file_and_raises_leaves_the_file(loop, monkeypatch):
    rv = stub_reviewer(loop, monkeypatch)

    def boom(request, hours, between=None):
        (Path(request.cwd) / "dirty-from-stub.txt").write_text("x\n")
        raise RuntimeError("adapter died")

    monkeypatch.setattr(review.dispatch.agents, "run", boom)
    outcome = rv.run_review(1, "", "stub")
    assert "changed files in a read-only review: dirty-from-stub.txt; the worktree was left as it is" in outcome
    assert (Path(loop.wt) / "dirty-from-stub.txt").exists() and not loop.comments()


def test_review_templates_and_skill_policy_come_from_the_adapter(loop, monkeypatch):
    cases = []

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        cases.append((vendor, prompt, output, settings))
        if agents.ADAPTERS[vendor].REVIEW_DELIVERY == "reply":
            return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                    "reply": "ok\nREVIEW: pass", "model": "", "defer": ""}
        Path(output).write_text("ok")
        return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                "reply": "ok", "model": "gpt-test" if vendor == "codex" else "", "defer": ""}

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    env = session.resolve(loop.env)
    for vendor in ("claude", "codex", "grok"):
        cases.clear()
        if vendor == "grok":
            loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
            Path(loop.env["STATE"], f"pr-{PR}-authors").write_text("owner\nclaude\n")
        else:
            loop.gh.set(headRefName="cursor/issue-297", author={"login": "grok"})
            Path(loop.env["STATE"], f"pr-{PR}-authors").write_text("grok\n")
        rv = review.Review(env, review.telemetry.from_env(env, issue="297", pr=PR), PR, loop.wt, "297", "")
        assert rv.run_review(1, "", vendor) == "REVIEW: pass"
        prompt, output, settings = cases[0][1], cases[0][2], cases[0][3]
        adapter = agents.ADAPTERS[vendor]
        if adapter.REVIEW_SKILL_POLICY == "direct":
            assert "don't read the `code-review` skill" in prompt
        elif adapter.REVIEW_SKILL_POLICY == "diff_size":
            assert "mattpocock-skills:code-review" in prompt or "review it yourself" in prompt
        else:
            assert "mattpocock-skills:code-review" not in prompt
            assert "don't read the `code-review` skill" not in prompt
        if adapter.REVIEW_DELIVERY == "reply":
            assert not output
        else:
            assert output.endswith(f"/scratch/review-{PR}-1.md")
            assert settings.endswith("review-settings.json")


def test_screenshot_delivery_follows_adapter_constant(loop, monkeypatch):
    shoot(loop, "01-a.png")
    seen = []

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        if role == "screenshot_review":
            seen.append(prompt)
            Path(output).write_text("## Must fix\nnone\n## Checks\n1. verified\n## Screenshots\n- 01-a.png — ok")
            return {"rc": 0, "status": "success", "outcome": "REVIEW: pass", "reply": "", "model": "", "defer": ""}
        if output:
            Path(output).write_text("ok")
        return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                "reply": "ok\nREVIEW: pass", "model": "", "defer": ""}

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    for vendor in ("claude", "codex"):
        seen.clear()
        loop.reviews[:] = ["pass"]
        loop.merged.clear()
        monkeypatch.setenv("PREFER_SCREENSHOT_REVIEWER", vendor)
        assert screen_run(loop) == 0
        prompt = seen[0]
        if agents.ADAPTERS[vendor].SCREENSHOT_DELIVERY == "final_message":
            assert "Include the full review in your final message" in prompt
        else:
            assert "Write the comment to" in prompt and "Write tool" in prompt
        tool = agents.ADAPTERS[vendor].SCREENSHOT_TOOL
        assert f"({tool})" in prompt and tool
        other = {"claude", "codex"} - {vendor}
        assert all(agents.ADAPTERS[o].SCREENSHOT_TOOL not in prompt for o in other)


def test_handoff_accepts_stub_review_comment_retry():
    body = "<!-- baton-review round=1 by=stub -->\nfindings"
    binding = {"pr": "1", "round": 1, "head": "a" * 40, "base": "main", "issue": "9",
               "body": body, "digest": handoff.body_digest(body), "description": "c" * 64,
               "feedback": "d" * 64, "outcome": "REVIEW: changes", "run_id": "",
               "comment_ids": [], "author": "owner", "reviewer": "stub"}
    assert handoff._binding_valid(handoff.REVIEW_POST, "1", binding) is True


def test_review_loop_pins_when_adapter_declares_continuity(loop, monkeypatch):
    pins = []
    real_resume = review.Review.resume_worker

    def tracking_resume(self, role, pinned=False):
        pins.append(pinned)
        return real_resume(self, role, pinned=pinned)

    monkeypatch.setattr(review.Review, "resume_worker", tracking_resume)
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    loop.reviews[:] = ["pass"]
    assert loop.run(fixer="pool", reviewer="grok") == 0
    assert pins and pins[0] is True

    pins.clear()
    loop.agents.clear()
    loop.fixes.clear()
    loop.merged.clear()
    loop.reviews[:] = ["pass"]
    loop.gh.set(headRefName="cursor/issue-297", author={"login": "grok"})
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert pins and pins[0] is False


def test_a_transient_stub_review_comment_post_writes_a_valid_record_and_replays(loop, monkeypatch):
    """Stub's reply-protocol comment post retries through handoff like Grok's (#113)."""
    from subprocess import CompletedProcess

    admit_stub(loop, monkeypatch)
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    loop.reviews[:] = ["pass"]
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    runs, call = [], review.pr_helpers.call

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None):
        runs.append(tag)
        return {"rc": 0, "status": "success", "outcome": "REVIEW: pass",
                "reply": "stub review findings\nREVIEW: pass", "model": "stub-1", "defer": ""}

    def flaky_comment(*args, **kwargs):
        if args[:2] == ("pr", "comment") and clock["now"] < 1_060:
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    monkeypatch.setattr(review.pr_helpers, "call", flaky_comment)
    assert loop.run(fixer="pool", reviewer="stub") == 75
    saved = handoff.load_retry(session.resolve(loop.env), "297", "review_comment_post_failed", str(PR))
    assert saved["continuation"]["reviewer"] == "stub"
    assert saved["continuation"]["body"].startswith("<!-- baton-review round=1 by=stub model=stub-1 -->\n")
    assert handoff._binding_valid(handoff.REVIEW_POST, str(PR), saved["continuation"]) is True
    clock["now"] = 1_060
    assert loop.run(fixer="pool", reviewer="stub") == 0
    assert len(runs) == 1
    assert loop.comments()[0].startswith("<!-- baton-review round=1 by=stub model=stub-1 -->\n")
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))



@pytest.mark.parametrize("vendor,expected", [("stub", True), ("grok", True), ("claude", False), ("codex", False)])
def test_review_vendor_selection_pins_by_adapter_continuity(monkeypatch, vendor, expected):
    seen = {}

    def fake_choose(env, role, current, *args, pinned=False, **kwargs):
        seen["pinned"] = pinned
        return current

    monkeypatch.setattr(review.pick, "choose", fake_choose)
    monkeypatch.setattr(review.pick, "all_vendors", lambda env: [])
    rv = review.Review({}, None, "1", "/tmp", "1", "")
    assert rv.review_vendor(vendor) == vendor
    assert seen["pinned"] is expected


# --- same-vendor review as the last resort (#221) -------------------------------------------

def through_dispatch(loop, monkeypatch, module, vendor, reply, reported="", edit=None):
    """Run reviews through the real pick, dispatch and adapter, faking only the vendor CLI."""
    from baton import dispatch
    env = session.resolve(loop.env)
    if edit:
        path = Path(loop.env["CTX"], "routes.toml")
        path.write_text(edit(env.config.source.read_text()))
        cfg = load(path)
        env.config = replace(cfg, paths=replace(env.config.paths, self_dir=BIN))
    loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    for other in ("claude", "codex", "grok"):
        if other != vendor:
            Path(loop.env["STATE"], f"{other}-cooldown-until").write_text("1999999999\n")
    rv = review.Review(env, review.telemetry.from_env(env, issue="297", pr=PR), PR, loop.wt, "297", "")
    monkeypatch.setattr(rv, "vendors", lambda: ["claude", "codex", "grok"])
    calls = []

    def cli(args, log, minutes, child, **kwargs):
        calls.append((args, child))
        message = {"role": "assistant", "content": [{"type": "text", "text": reply}]}
        if reported:
            message["model"] = reported
        log.write_text(json.dumps({"type": "assistant", "parent_tool_use_id": None, "message": message}) + "\n"
                       + json.dumps({"type": "result", "subtype": "success", "result": reply}) + "\n")
        if vendor == "claude":
            Path(env.dirs.scratch, f"review-{PR}-{len(calls)}.md").write_text("findings\n")
        return 0

    monkeypatch.setattr(module, "run_cli", cli)
    monkeypatch.setattr(dispatch.agents, "preflight", lambda *_: "")
    monkeypatch.setattr(dispatch.vendors, "vendor_blocked", lambda *_: "")
    monkeypatch.setattr(review.dispatch, "dispatch", dispatch_run)
    return rv, calls


def review_modes(loop):
    return [line for body in loop.comments() for line in body.splitlines() if line.startswith("Review mode:")]


def dispatched(call, flag="--model"):
    args, _ = call
    return args[args.index(flag) + 1]


@pytest.mark.parametrize("writers, requested, mode", [
    (["claude-opus-5-5"], "sonnet", "same-vendor-different-model"),
    (["claude-opus-5-5", "claude-sonnet-5-5"], "opus", "same-model-fresh-context"),
])
def test_claude_reviews_its_own_pr_on_the_resolved_model_in_every_round(loop, monkeypatch, writers, requested, mode):
    from baton import claude_cli
    ran_on = f"claude-{requested}-5-5"
    wrote(loop, "claude", *writers)
    rv, calls = through_dispatch(loop, monkeypatch, claude_cli, "claude", "REVIEW: pass", reported=ran_on)
    for number in (1, 2):
        assert rv.run_review(number, "", None) == "REVIEW: pass"
    assert len(calls) == 2
    for call in calls:
        assert dispatched(call) == requested
        assert dispatched(call, "--effort") == "medium"
        assert call[1]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"
    assert review_modes(loop) == [f"Review mode: {mode} (claude/{ran_on})."] * 2
    assert not loop.labelled("ready-for-human")


@pytest.mark.parametrize("reported", ["claude-opus-5-5", ""])
def test_a_run_on_a_writers_model_or_none_is_posted_as_fresh_context(loop, monkeypatch, reported):
    """The pre-run pick was distinct (sonnet); a capacity fallback may still serve another model."""
    from baton import claude_cli
    wrote(loop, "claude", "claude-opus-5-5")
    rv, calls = through_dispatch(loop, monkeypatch, claude_cli, "claude", "REVIEW: pass", reported=reported)
    assert rv.run_review(1, "", None) == "REVIEW: pass"
    assert dispatched(calls[0]) == "sonnet"
    assert review_modes(loop) == [f"Review mode: same-model-fresh-context (claude/{reported or 'unknown'})."]
    assert loop.comments()[0].split("\n")[0] == f"<!-- baton-review round=1 by=claude model={reported or 'unknown'} -->"


@pytest.mark.parametrize("writer, requested, mode, labelled", [
    ("composer-9", "grok-4.7", "same-vendor-different-model", "grok-4.7"),
    ("unknown", "grok-4.7", "same-model-fresh-context", "grok-4.7"),
])
def test_grok_reviews_its_own_pr_when_nobody_else_can(loop, monkeypatch, writer, requested, mode, labelled):
    from baton import grok_cli
    wrote(loop, "grok", writer)
    rv, calls = through_dispatch(loop, monkeypatch, grok_cli, "grok", "findings\nREVIEW: pass")
    assert rv.run_review(1, "", None) == "REVIEW: pass"
    assert dispatched(calls[0], "-m") == requested
    assert review_modes(loop) == [f"Review mode: {mode} (grok/{labelled})."]
    assert loop.comments()[0].split("\n")[0] == f"<!-- baton-review round=1 by=" f"grok model={labelled} -->"
    assert not loop.labelled("ready-for-human")
