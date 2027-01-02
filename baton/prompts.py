"""Prompt templates: replace {{KEY}} placeholders.

    python -m baton.prompts TEMPLATE KEY VALUE [KEY VALUE ...]

The CLI fills adapter wording for the existing spec reviser template names.

The templates name no repository (#326). Shared rules live in `partials/NAME.md` next to the
templates; a `{{> NAME}}` line of the selected template (and only of it) is replaced by that
file first, its lines indented like the marker. A writer or reviewer run passes BASE_FACTS and gets
`partials/base-note.md` even when its template has no line for it. The watched repository fills in first, from its
configuration: a same-named template in `repo.prompt_dir` replaces the shipped one (the spec
revisers share one shipped template but keep their own names; see render_reviser),
{{REPO_NOTES}} takes `repo.prompt_notes` for this template (its line goes when there are none),
then {{OWNER}}, {{GH_REPO}}, {{CI_COMMAND}}, {{VERIFY_COMMAND}} and {{E2E_HOOK}}. {{CI_COMMAND}} is the repository's raw command;
{{VERIFY_COMMAND}} is the command the agent runs to reach it: the launcher's absolute path for an adapter with
the VERIFY_LAUNCHER capability (#638), else the raw command. The caller's keys follow, one after another in
the order given, as the bash render did. Configuration is trusted and goes first, so text the
caller passes in (an issue, a review) is never expanded as a placeholder of the repository's.
"""
import re
import sys
from pathlib import Path

from . import agents, checks, session

PARTIAL_LINE = re.compile(r"^([ \t]*)\{\{>[ \t]*([A-Za-z0-9_-]+)[ \t]*\}\}[ \t]*$", re.M)
PARTIAL_DEPTH = 3
SPEC_REVISER_TEMPLATE = "spec-prompt.md"
SHELL_SLOT = re.compile(r"^([ \t]*)\{\{SHELL_GUIDANCE\}\}[ \t]*$", re.M)
SPEC_SHELL_LINE = re.compile(r"^([ \t]*\d+\.[ \t]+)\{\{SPEC_SHELL_RULES\}\}[ \t]*$", re.M)
SPEC_SHELL_STANDALONE = re.compile(r"^([ \t]*)\{\{SPEC_SHELL_RULES\}\}[ \t]*$", re.M)
SPEC_SHELL_INLINE = re.compile(r"^([ \t]*)(.*?)\{\{SPEC_SHELL_RULES\}\}(.*)$", re.M)
PLAIN_SHELL ="Shell commands: keep them simple, one command per call."
NOTES_LINE =re.compile(r"^[ \t]*\{\{REPO_NOTES\}\}[ \t]*\n?", re.M)
NARROW_READING_GUIDANCE = (
    "Read narrowly: locate symbols with rg -n or git grep, then read the relevant line ranges and callers. "
    "Use rg -l when only filenames are needed. Keep exploratory output to about 100 lines per call; narrow a query "
    "that exceeds it and inspect every relevant match. Expand to a whole file or repository-wide search when needed "
    "to establish correctness."
)
READING_GUIDANCE = (NARROW_READING_GUIDANCE + " In follow-up rounds, start with the changed points and diff; "
                    "reuse facts in the supplied context after checking they still hold.")

VERIFY_GUIDANCE = {
    "DEV_VERIFY": "Done means: after committing, run `{{VERIFY_COMMAND}}` (it runs `{{CI_COMMAND}}`) and fix every "
                  "reported code-check failure. The runner repeats this before pushing; skipping it only costs a repair round.",
    "FIX_VERIFY": "Run `{{CI_COMMAND}}` and fix reported failures. The runner repeats CI checks before pushing; "
                  "skipping them only costs a repair round.",
    "CONFLICT_VERIFY": "The runner runs `{{CI_COMMAND}}` after you; run `{{VERIFY_COMMAND}}` first and fix what the merge broke.",
    "REPAIR_VERIFY": "Run `{{VERIFY_COMMAND}}` (it runs `{{CI_COMMAND}}`) after your commit; the runner will repeat it "
                     "before pushing. A fix outside the repository, such as installing a missing tool, needs no commit: "
                     "report it the same way and the runner repeats the checks.",
    "REPAIR_TEST_COMMAND": "Run `{{VERIFY_COMMAND}}` or a single e2e spec as one command (when `{{E2E_HOOK}}` is not empty, "
                           "run an e2e spec with exactly `{{E2E_HOOK}} {{WORKTREE}} [playwright arguments]` and no other launcher; "
                           "the repository's agent docs, which AGENTS.md points to, name any arguments).",
}


def name_of(template):
    """dev-prompt.md -> dev, codex-spec-prompt.md -> codex-spec."""
    return Path(template).name.removesuffix(".md").removesuffix("-prompt")


def expand_partials(text, shipped, repo, used=None):
    """TEXT with each `{{> name}}` line replaced by the partial `name.md`: the repository's
    `prompt_dir/partials/` first, then the shipped SHIPPED directories. A partial may include
    others (a line of its own, indented with its marker) down to PARTIAL_DEPTH levels, and an
    unknown or too deeply nested one is an error. A set passed as USED collects the names expanded."""
    def partial(match, depth):
        indent, name = match[1], match[2]
        if used is not None:
            used.add(name)
        if depth >= PARTIAL_DEPTH:
            raise ValueError(f"prompt partial {name!r} is nested too deep")
        for directory in ((repo.prompt_dir / "partials",) if repo.prompt_dir is not None else ()) + shipped:
            if (directory / f"{name}.md").is_file():
                found = (directory / f"{name}.md").read_text().rstrip("\n")
                found = PARTIAL_LINE.sub(lambda inner: partial(inner, depth + 1), found)
                return "\n".join(indent + line if line else line for line in found.split("\n"))
        raise ValueError(f"unknown prompt partial {name!r}")
    return PARTIAL_LINE.sub(lambda match: partial(match, 0), text)


def shell_guidance(text, adapter):
    """TEXT with the trusted shell guidance slots resolved for ADAPTER: `{{SHELL_GUIDANCE}}` and the
    spec reviser's numbered `{{SPEC_SHELL_RULES}}` line. An adapter that sets SHELL_PARTIAL gets a
    heading and a `{{> shell-denials}}` line of its own (expanded afterwards); the others get plain
    guidance, and the reviser keeps its adapter text. This runs on the template source, before the
    caller's values are filled in, so caller text that looks like a slot stays literal."""
    claude = bool(getattr(adapter, "SHELL_PARTIAL", False))

    def slot(match):
        indent = match[1]
        return f"{indent}Shell commands:\n{indent}{{{{> shell-denials}}}}" if claude else indent + PLAIN_SHELL
    text = SHELL_SLOT.sub(slot, text)
    if claude:
        text = SPEC_SHELL_LINE.sub(lambda m: f"{m[1]}Shell commands:\n{' ' * len(m[1])}{{{{> shell-denials}}}}", text)
        text = SPEC_SHELL_STANDALONE.sub(lambda m: f"{m[1]}{{{{> shell-denials}}}}", text)
        text = SPEC_SHELL_INLINE.sub(inline, text)
    return text


def inline(match):
    """A line with other text around the placeholder: that text, then the partial on its own line.
    Every placeholder on the line is resolved, so the text after one is handled the same way."""
    indent, before, after = match[1], match[2].rstrip(), match[3].strip()
    head = f"{indent}{before}\n" if before else ""
    tail = "\n" + SPEC_SHELL_INLINE.sub(inline, indent + after) if after else ""
    return f"{head}{indent}{{{{> shell-denials}}}}{tail}"


def render(template, pairs, env=None, shipped_name=None, adapter=None):
    """TEMPLATE's name picks the repository override and notes. Without an override the file
    SHIPPED_NAME next to TEMPLATE is read, when given, instead of TEMPLATE itself. ADAPTER (a
    registered adapter module) selects the shell guidance of the templates that have a slot."""
    repo = session.resolve(env).repo
    template = Path(template)
    source = template.with_name(shipped_name) if shipped_name else template
    shipped = (source.parent / "partials", source.resolve().parent / "partials")
    if repo.prompt_dir is not None and (repo.prompt_dir / template.name).is_file():
        source = repo.prompt_dir / template.name
    given = dict(pairs)
    text = shell_guidance(source.read_text().rstrip("\n"), adapter)
    used = set()
    text = expand_partials(text, shipped, repo, used)
    for field, partial in (("BASE_FACTS", "base-note"), ("RUNNER_VERIFICATION", "review-ci")):
        if field in given and partial not in used:
            # An override without the line still gets the rule and the facts.
            text += "\n\n" + expand_partials("{{> " + partial + "}}", shipped, repo)
    notes = dict(repo.prompt_notes).get(name_of(template), "").strip()
    text = text.replace("{{REPO_NOTES}}", notes) if notes else NOTES_LINE.sub("", text)
    focused = getattr(adapter, "focused_test_guidance", None)
    focused_note = (focused(repo.agy_focused_test_hook, repo.agy_focused_test_forms)
                    if focused and repo.agy_focused_test_hook else "")
    for key, default in VERIFY_GUIDANCE.items():
        text = text.replace("{{" + key + "}}", ("" if key == "REPAIR_TEST_COMMAND" else focused_note)
                            if focused_note else default)
    base = given.get("BASE", "origin/main")
    ci_command = repo.ci_command.replace("{base}", base)
    launcher = getattr(adapter, "VERIFY_LAUNCHER", False)
    for key, value in (("OWNER", repo.owner), ("GH_REPO", given.get("GH_REPO", repo.gh_repo)),
                       ("READING_GUIDANCE", READING_GUIDANCE),
                       ("NARROW_READING_GUIDANCE", NARROW_READING_GUIDANCE),
                       ("CHECKS_HEADING", checks.HEADING),
                       ("CI_COMMAND", ci_command),
                       ("VERIFY_COMMAND", str(adapter.verify_launcher()) if launcher else ci_command),
                       ("E2E_HOOK", str(repo.e2e_hook or ""))):
        text = text.replace("{{" + key + "}}", value)
    for key, value in pairs:
        text = text.replace("{{" + key + "}}", value)
    return text


def render_reviser(adapter, self_dir, pairs, env=None):
    """The spec reviser prompt for ADAPTER (an adapter module): one shipped template for all of
    them, filled with the adapter's SPEC_TEXT; its SPEC_TEMPLATE names the override and notes."""
    return render(Path(self_dir) / adapter.SPEC_TEMPLATE, [*adapter.SPEC_TEXT.items(), *pairs], env,
                  shipped_name=SPEC_REVISER_TEMPLATE, adapter=adapter)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: python -m baton.prompts TEMPLATE [KEY VALUE ...]", file=sys.stderr)
        return 2
    template = Path(argv[0])
    rest = argv[1:]
    pairs = list(zip(rest[::2], rest[1::2]))
    # Adapters that share a lookup name also share its wording.
    # The registered vendor wins when several adapters share the name; the filename decides otherwise.
    candidates = [(name, mod) for name, mod in agents.ADAPTERS.items() if mod.SPEC_TEMPLATE == template.name]
    named = dict(pairs).get("VENDOR")
    adapter = next((mod for name, mod in candidates if name == named), None) or next((mod for _, mod in candidates), None)
    if adapter is None:
        output = render(template, pairs)
    else:
        output = render_reviser(adapter, template.parent, pairs)
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
