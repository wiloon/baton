"""Owner comment commands on a held task PR (#697): `/baton review` and `/baton fix <text>`.

Once per tick the owner's `/baton ...` comments on open PRs labelled ready-for-human are read, and
the newest valid command of the PR's latest handoff sets the pipeline labels, at most once. There is
no command retry record. A reply carrying `<!-- baton​-command id=N -->` marks comment N as
handled, and both writes (the label edit and every reply) are a single attempt (`backoff=()`)."""
import re

from . import checkpoint, names, notify, pr_contract, review
from . import pr as pr_helpers

HELD = "ready-for-human"
PIPELINE = {"review": "agent-review", "fix": "agent-fix"}
COMMAND = re.compile(r"/baton(?:\s|$)")
USAGE = ("Commands (owner only, on a PR baton handed back to you):\n"
         "- `/baton review`: baton reviews the PR again.\n"
         "- `/baton fix <text>`: baton fixes the PR as the text says; the text is required.")
PR_FIELDS = "state,isDraft,isCrossRepository,headRefName,author"


def marker(comment_id):
    return f"<!-- baton​-command id={comment_id} -->"


def parse(comment):
    """(kind, text) of a command comment: kind `review`, `fix` (with its text) or `usage` for any other
    `/baton ...` line, `fix` without text included. None when COMMENT is not a command."""
    body = comment.get("body") or ""
    first, _, rest = body.partition("\n")
    if not COMMAND.match(first):
        return None
    words = first.split(None, 2)
    sub = words[1] if len(words) > 1 else ""
    text = "\n".join([words[2] if len(words) > 2 else "", rest]).strip()
    if sub == "review":
        return "review", text
    if sub == "fix" and text:
        return "fix", text
    return "usage", text


def held_pr(pr, owner):
    """Whether PR (a `gh pr view --json` dict) is a held task PR the commands act on: it still carries
    ready-for-human and pr_contract.route takes it as an agent task PR (the one both pickers accept)."""
    labels = {label.get("name") for label in pr.get("labels") or []}
    return HELD in labels and pr_contract.route(pr, owner) == "agent"


def why_not(pr, owner):
    """The reason a command on PR changes nothing."""
    labels = {label.get("name") for label in pr.get("labels") or []}
    if HELD not in labels:
        return f"the PR no longer carries `{HELD}`"
    if pr.get("isDraft"):
        return "the PR is a draft"
    if pr.get("isCrossRepository"):
        return "the PR comes from another repository"
    if (pr.get("author") or {}).get("login") != owner:
        return "the PR's author is not trusted"
    return "the PR is not a baton task PR (an `agent/issue-N` branch of this repository)"


def read_events(tick, pr):
    """The PR's issue events, or None when they cannot be read completely."""
    pages = tick.gh_json("api", f"repos/{tick.gh_repo}/issues/{pr}/events?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        return None
    events = [event for page in pages for event in page]
    return events if all(isinstance(event, dict) for event in events) else None


def handoff_label(events):
    """The latest ready-for-human application, including an episode since removed."""
    labeled = [event for event in events if event.get("event") == "labeled"
               and (event.get("label") or {}).get("name") == HELD and type(event.get("id")) is int
               and isinstance(event.get("created_at"), str)]
    return max(labeled, key=lambda event: event["id"], default=None)


def commands_since(comments, owner, since):
    found = []
    for comment in comments:
        parsed = parse(comment)
        if (parsed and (comment.get("user") or {}).get("login") == owner and since
                and (comment.get("created_at") or "") > since and type(comment.get("id")) is int):
            found.append((comment["id"], *parsed, comment["created_at"]))
    return sorted(found, key=lambda c: (c[3], c[0]))


def say(tick, pr, comment_id, text):
    """One attempt at the reply to command COMMENT_ID; a failure is logged and nothing else happens."""
    result = pr_helpers.gh("pr", "comment", pr, "-R", tick.gh_repo, "--body", f"{marker(comment_id)}\n{text}",
                           backoff=())
    if result.returncode != 0:
        tick.log(f"PR #{pr}: reply to command {comment_id} not posted{pr_helpers.why(result)}")


def apply(tick, pr, command, superseded):
    """The newest valid COMMAND of PR's handoff: its label edit (one attempt) and its reply."""
    comment_id, kind, _ = command
    checkpoint.retire_reuse(tick.state, pr)
    if kind == "fix" and (tick.state / f"owner-fix-feedback-{pr}").exists():
        return say(tick, pr, comment_id, "Not applied: an earlier owner fix left saved feedback that the next fix would "
                   f"use instead of this command. The PR stays `{HELD}`.")
    target = PIPELINE[kind]
    drop = [HELD, *(label for label in PIPELINE.values() if label != target)]
    edit = pr_helpers.gh("pr", "edit", pr, "-R", tick.gh_repo, "--add-label", target,
                         *(arg for label in drop for arg in ("--remove-label", label)), backoff=())
    if edit.returncode != 0:
        tick.log(f"PR #{pr}: command {comment_id} not applied{pr_helpers.why(edit)}")
        text = ("Not applied: the label edit failed. The PR is unchanged; issue the command again.")
    else:
        text = f"{'Back to review' if kind == 'review' else 'Fix requested'}: `{target}` added, `{HELD}` removed."
    if superseded:
        text += " Superseded earlier commands: " + ", ".join(f"#{c}" for c in superseded) + "."
    say(tick, pr, comment_id, text)


def handle(tick, number):
    """Read PR NUMBER's comments and handoff and answer what is new. A PR that cannot be read is
    skipped this tick."""
    pr = str(number)
    comments = review.read_rows(tick.gh_repo, "issues", pr, "comments")
    events = read_events(tick, pr)
    if comments is None or events is None:
        tick.log(f"PR #{pr}: comments or events unreadable; owner commands skipped")
        return
    handled = {c["body"].split("\n", 1)[0] for c in comments
               if (c.get("user") or {}).get("login") == tick.owner and (c.get("body") or "").startswith("<!-- baton​-command")}
    since = (handoff_label(events) or {}).get("created_at")
    found = commands_since(comments, tick.owner, since)
    pending = [c for c in found if f"{marker(c[0])}" not in handled]
    for comment_id, kind, _, _ in pending:
        if kind == "usage":
            say(tick, pr, comment_id, USAGE)
    valid = [c for c in found if c[1] != "usage"]
    if not valid or valid[-1] not in pending:
        return
    command, older = valid[-1], valid[:-1]
    current = tick.gh_json("pr", "view", pr, "-R", tick.gh_repo, "--json", f"{PR_FIELDS},labels")
    if not isinstance(current, dict):
        tick.log(f"PR #{pr}: could not read the PR; owner command left for the next tick")
        return
    if not held_pr(current, tick.owner):
        reason = why_not(current, tick.owner)
        for comment_id, *_ in (c for c in valid if c in pending):
            say(tick, pr, comment_id, f"Not applied: {reason}. Commands act only on a held baton task PR.")
        return
    apply(tick, pr, command[:3], [c[0] for c in older])


def run(tick):
    """Answer the owner's commands on every held PR. Never ends the tick."""
    listed = tick.gh_json("pr", "list", "-R", tick.gh_repo, "--state", "open", "--label", HELD, "--limit", "100",
                          "--json", "number,headRefName")
    for found in listed if isinstance(listed, list) else ():
        try:
            pr = str(found["number"])
            saved = checkpoint.read(tick.state / f"review-pending-{pr}") or {}
            if (not saved.get("promotion") and not checkpoint.read_dormant(tick.state, pr)
                    and tick.has_saved_state(pr, names.issue_of(found.get("headRefName") or "") or "")):
                continue
            handle(tick, found["number"])
        except Exception as error:   # one PR's failure ends neither the others nor the tick
            notify.log(f"PR #{found.get('number')}: owner commands failed: {error}")
