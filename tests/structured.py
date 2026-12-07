"""The structured test record the verify and nightly hooks write to $VERIFY_RESULTS, built once for every suite."""
import json

SAME = {"type": "Error", "message": "expected 1 got 2", "site": "e2e/a.spec.ts:10"}


def result_line(file="e2e/a.spec.ts", title="adds a card", status="failed", error=SAME, project="chromium"):
    data = {"suite": "e2e", "project": project, "file": file, "title": title, "status": status}
    if status == "failed":
        data["error"] = error
    return "BATON-TEST " + json.dumps(data)
