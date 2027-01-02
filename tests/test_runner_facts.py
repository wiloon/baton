"""Runner verification facts for PR code reviews (#1232)."""
from types import SimpleNamespace

from baton import runner_facts
from baton.fix import append_verify_record
from conftest import git_with_identity, init_empty_repo, sh


def make_env(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(dirs=SimpleNamespace(logs=logs))


def make_repo(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    base = init_empty_repo(wt)
    sh(wt, "git", "update-ref", "refs/remotes/origin/main", base)
    (wt / "a.txt").write_text("one\n")
    sh(wt, "git", "add", "a.txt")
    head = git_with_identity(wt, "commit", "-q", "-m", "feat: one")
    head = sh(wt, "git", "rev-parse", "HEAD")
    return wt, base, head


def commit_tree(wt, tree, *parents, message="x"):
    args = [arg for parent in parents for arg in ("-p", parent)]
    return sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree, *args, "-m", message)


def run_record(run_id, wt, *, commit=None, tree=None, pr="42", issue="1232", by="runner", scope="checks",
               dirty="no", rc=0, command=None):
    commit = sh(wt, "git", "rev-parse", "HEAD") if commit is None else commit
    tree = sh(wt, "git", "rev-parse", "HEAD^{tree}") if tree is None else tree
    record = {"type": "run", "id": run_id, "tag": f"pr-{pr}-verify-0", "issue": issue, "pr": pr,
              "by": by, "scope": scope, "commit": commit, "tree": tree, "dirty": dirty, "rc": rc,
              "finished": "2026-12-05T10:00:00Z"}
    if command is not None:
        record["command"] = command
    return record


def disposition(run_id, value="passed"):
    return {"type": "disposition", "id": run_id, "disposition": value, "at": "2026-12-05T10:00:01Z"}


def write_records(env, records):
    for record in records:
        append_verify_record(env.dirs.logs, record)


def test_passing_run_on_head_with_ci_command(tmp_path):
    env = make_env(tmp_path)
    wt, _, head = make_repo(tmp_path)
    write_records(env, [run_record("r1", wt, command="task ci:changed"), disposition("r1", "passed")])
    out = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert f"passed (rc=0) on `{head[:7]}` (same commit as PR head)" in out
    assert "`task ci:changed`" in out


def test_passing_run_with_verify_hook_renders_fixed_label_and_no_legacy_fallback(tmp_path):
    env = make_env(tmp_path)
    wt, _, head = make_repo(tmp_path)
    write_records(env, [run_record("r1", wt, command="verify_hook"), disposition("r1", "passed")])
    out = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert "host verify hook" in out

    env2 = make_env(tmp_path / "legacy")
    write_records(env2, [run_record("r2", wt), disposition("r2", "passed")])
    out2 = runner_facts.review_facts(env2, wt, "42", "1232", head)
    assert "command not recorded" in out2


def test_same_tree_after_signoff_and_merge_of_head(tmp_path):
    env = make_env(tmp_path)
    wt, base, head = make_repo(tmp_path)
    head_tree = sh(wt, "git", "rev-parse", "HEAD^{tree}")
    pre_signoff = commit_tree(wt, head_tree, base, message="before sign-off")
    write_records(env, [run_record("r1", wt, commit=pre_signoff, tree=head_tree, command="verify_hook"),
                        disposition("r1", "passed")])
    out = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert f"`{pre_signoff[:7]}`" in out and "same tree as PR head" in out

    merged = commit_tree(wt, sh(wt, "git", "rev-parse", "origin/main^{tree}"), pre_signoff, base, message="merge")
    merged_tree = sh(wt, "git", "rev-parse", f"{merged}^{{tree}}")
    write_records(env, [run_record("r2", wt, commit=merged, tree=merged_tree, command="verify_hook"),
                        disposition("r2", "passed")])
    out_merge = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert f"`{merged[:7]}`" in out_merge and "merge of the PR head" in out_merge


def test_continued_failure_followed_by_e2e_only_pass_reads_as_failed_continued(tmp_path):
    env = make_env(tmp_path)
    wt, _, head = make_repo(tmp_path)
    write_records(env, [
        run_record("r1", wt, rc=1, command="verify_hook"),
        disposition("r1", "continued"),
        run_record("r2", wt, scope="gate-only", rc=0),
        disposition("r2", "gate_passed"),
    ])
    out = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert "failed (continued, rc=1)" in out
    assert "passed" not in out


def test_record_without_disposition_shows_rc_and_is_not_passed(tmp_path):
    env = make_env(tmp_path)
    wt, _, head = make_repo(tmp_path)
    write_records(env, [run_record("r1", wt, rc=0, command="pytest")])
    out = runner_facts.review_facts(env, wt, "42", "1232", head)
    assert "rc=0, no disposition recorded" in out
    assert "passed" not in out


def test_older_commit_and_no_records(tmp_path):
    env = make_env(tmp_path)
    wt, _, old_head = make_repo(tmp_path)
    old_tree = sh(wt, "git", "rev-parse", "HEAD^{tree}")
    (wt / "b.txt").write_text("two\n")
    sh(wt, "git", "add", "b.txt")
    git_with_identity(wt, "commit", "-q", "-m", "feat: two")
    new_head = sh(wt, "git", "rev-parse", "HEAD")

    assert f"no runner verification recorded for PR head `{new_head[:7]}`" in runner_facts.review_facts(
        env, wt, "42", "1232", new_head)

    write_records(env, [run_record("r1", wt, commit=old_head, tree=old_tree, command="pytest"),
                        disposition("r1", "passed")])
    out = runner_facts.review_facts(env, wt, "42", "1232", new_head)
    assert f"no runner verification for PR head `{new_head[:7]}`" in out
    assert f"`{old_head[:7]}`" in out
