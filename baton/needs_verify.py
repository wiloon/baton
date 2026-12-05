"""The verification queue after a merge (ADR 0031, decisions 2 and 3): a PR merged with checks
the owner still has to look at records them before its ctx is removed, and `file` opens the one
`needs-verify` issue for them after the merge. The issue number goes into the record only after
the create succeeded, so a replay creates nothing twice and a failed create is retried
(docs/research/prior-art-recovery-and-execution.md §1, idempotency key = the PR number)."""
import json
import os
import re
import sys
import time
from pathlib import Path

from . import check_verdicts, design_findings, eligibility, notify, pr as pr_helpers

LABEL = "needs-verify"
ISSUE_URL = re.compile(r"/issues/(\d+)\s*$")


def path(state_dir, pr):
    return Path(str(state_dir), f"needs-verify-pr-{pr}.json")


def entries(listed, left, comment, design):
    """What the merge queues: each check of LEFT (not verified, or held by an open design finding)
    with the reviewer's reason and the findings on it, and the open findings no current check
    carries."""
    reasons = check_verdicts.reasons(comment, len(listed))
    queued = [{"check": check, "reason": reasons[n],
               "findings": [item["id"] for item in design if check in item["checks"]]}
              for n, check in enumerate(listed) if check in left]
    orphans = [item for item in design if any(check not in listed for check in item["checks"])]
    return queued, orphans


def finding_record(item):
    disagree = item.get("disagree") or {}
    return {"id": item["id"], "text": item["text"], "checks": list(item["checks"]),
            "answer": design_findings.answer_text(item).strip(),
            "reviewer": disagree.get("reviewer", ""), "fixer": disagree.get("fixer", "")}


def record(state_dir, pr, *, title, url, issue, queued, design, shots):
    """Write the record (atomically) for a merged PR with at least one queued item."""
    ids = {fid for item in queued for fid in item["findings"]}
    found = [finding_record(item) for item in design if item["id"] in ids or
             not set(item["checks"]) <= {q["check"] for q in queued}]
    data = {"pr": str(pr), "title": title, "url": url, "issue": str(issue or ""), "checks": queued,
            "findings": found, "shots": list(shots), "needs_verify_issue": None}
    target = path(state_dir, pr)
    temp = Path(f"{target}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    temp.replace(target)
    return data


def finding_lines(item):
    line = f"- {item['id']}: {item['text']}"
    if item["reviewer"] or item["fixer"]:
        line += f"\n  - reviewer: {item['reviewer']}\n  - fixer: {item['fixer']}"
    elif item["answer"]:
        line += f" {item['answer']}"
    return line


def render(data):
    pr, src = data["pr"], data["issue"]
    lines = [f"PR #{pr} merged with checks only a person can settle: {data['url']}"]
    if src:
        lines.append(f"Source issue: #{src}")
    lines += ["", "## Checks to verify", ""]
    by_id = {item["id"]: item for item in data["findings"]}
    for item in data["checks"]:
        lines.append(f"- {item['check']}" + (f" — {item['reason']}" if item["reason"] else ""))
        lines += [("  " + finding_lines(by_id[fid]).replace("\n", "\n  ")) for fid in item["findings"] if fid in by_id]
    carried = {fid for item in data["checks"] for fid in item["findings"]}
    loose = [item for item in data["findings"] if item["id"] not in carried]
    if loose:
        lines += ["", "## Open design findings", ""] + [finding_lines(item) for item in loose]
    if data["shots"]:
        lines += ["", "## Screenshots", "", "Sent on Telegram (GitHub cannot attach files to an issue): "
                  + ", ".join(data["shots"])]
    lines += ["", "Close this issue when the checks are settled, or open a new issue for what is wrong."]
    return "\n".join(lines) + "\n"


def existing(repo, pr, *, backoff=pr_helpers.BACKOFF):
    """The number of an open or closed `Verify #PR:` issue labelled needs-verify; None when there
    is none, False when the lookup failed."""
    found = pr_helpers.gh("issue", "list", "-R", repo, "--state", "all", "--label", LABEL,
                          "--limit", "200", "--json", "number,title", **pr_helpers.retry(backoff))
    if found.returncode != 0:
        return False
    try:
        rows = json.loads(found.stdout or "[]")
    except ValueError:
        return False
    for row in rows:
        if str(row.get("title", "")).startswith(f"Verify #{pr}:"):
            return row["number"]
    return None


def settled(state_dir, pr):
    """True when the PR has no record, or its record has an issue or nothing to file."""
    try:
        data = json.loads(path(state_dir, pr).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except ValueError:
        return False
    return bool(data.get("needs_verify_issue") or not data.get("checks") and not data.get("findings"))


def file(state_dir, repo, pr, *, backoff=pr_helpers.BACKOFF):
    """File the issue once. True when the PR has nothing (left) to file; False when a retry is due."""
    target = path(state_dir, pr)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except ValueError:
        notify.log(f"PR #{pr}: needs-verify record unreadable")
        return False
    if data.get("needs_verify_issue") or not data.get("checks") and not data.get("findings"):
        return True
    found = existing(repo, pr, **pr_helpers.retry(backoff))
    if found is False:
        notify.log(f"PR #{pr}: needs-verify lookup failed; retried on the next replay")
        return False
    if found is None:
        result, _ = pr_helpers.create_issue(repo, title=f"Verify #{pr}: {data['title']}", labels=[LABEL],
                                            body=render(data), context=f"PR #{pr}", **pr_helpers.retry(backoff))
        match = ISSUE_URL.search(result.stdout or "") if result.returncode == 0 else None
        if not match:
            notify.log(f"PR #{pr}: needs-verify issue not created{pr_helpers.why(result)}; retried on the next replay")
            return False
        found = int(match.group(1))
    data["needs_verify_issue"] = found
    temp = Path(f"{target}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    temp.replace(target)
    return True


def list_command(repo, now=None, out=None, err=None):
    """`python -m baton [--repo OWNER/NAME] verify-queue` (ADR 0032, decision 7): one row per open
    needs-verify issue, oldest first. Read-only; exit 0 for an empty queue, 1 for a nonempty one, 2
    when the queue cannot be read completely (nothing is printed then)."""
    out, err = out or sys.stdout, err or sys.stderr
    now = time.time() if now is None else now
    rows = eligibility.list_verify_queue(lambda *args: eligibility.default_gh_json(*args, quiet=True), repo.gh_repo)
    if rows is None:
        print(f"verify-queue: the open needs-verify issues of {repo.gh_repo} could not be read completely", file=err)
        return 2
    for row in rows:
        days = int(max(0, now - row.created) // 86400)
        print(f"#{row.number}\t{row.title}\t{days}d\t{row.url}", file=out)
    return 1 if rows else 0
