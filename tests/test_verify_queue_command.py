"""python -m baton [--repo OWNER/NAME] verify-queue (ADR 0032, decision 7), through bootstrap.main with a
fake `gh` and a fixed clock. The command is read-only: it creates no state."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from baton import bootstrap, pr as pr_helpers, tick
from test_repos import TWO

NOW = 1_800_000_000


def iso(days_ago, extra=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - days_ago * 86400 - extra))


def row(number, created, **extra):
    return {"number": number, "title": f"Verify #{number}", "state": "open", "created_at": created,
            "html_url": f"https://github.com/acme/app/issues/{number}", **extra}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    home = tmp_path / "absent"
    source = tmp_path / "config.toml"
    source.write_text(TWO.replace("~/", f"{home}/"))
    monkeypatch.setattr(bootstrap, "prepare", lambda _: pytest.fail("verify-queue prepares no state"))
    monkeypatch.setattr(tick, "Tick", lambda *a, **k: pytest.fail("verify-queue builds no tick"))
    monkeypatch.setattr(time, "time", lambda: NOW)
    fake = SimpleNamespace(calls=[], pages=[[]], fail_after=None)

    def gh(*args, **kwargs):
        fake.calls.append(args)
        if fake.fail_after is not None and len(fake.calls) > fake.fail_after:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        pages = fake.pages if isinstance(fake.pages, str) else json.dumps(fake.pages)
        return subprocess.CompletedProcess(args, 0, pages, "")
    monkeypatch.setattr(pr_helpers, "gh", gh)
    fake.run = lambda *extra: bootstrap.main(["--config", str(source), *extra])
    fake.untouched = lambda: not home.exists() and [p.name for p in tmp_path.iterdir()] == ["config.toml"]
    return fake


def test_the_queue_is_listed_across_pages_oldest_first_with_whole_day_ages(cli, capsys):
    cli.pages = [
        [row(9, iso(1, 3600)), row(4, iso(2)), row(3, iso(2), pull_request={}), row(7, iso(0, 60))],
        [row(5, iso(40, -3600)), row(2, iso(2))],   # the oldest is on the later page: 39 days 23 hours
    ]
    assert cli.run("--repo", "acme/app", "verify-queue") == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "#5\tVerify #5\t39d\thttps://github.com/acme/app/issues/5",
        "#2\tVerify #2\t2d\thttps://github.com/acme/app/issues/2",
        "#4\tVerify #4\t2d\thttps://github.com/acme/app/issues/4",
        "#9\tVerify #9\t1d\thttps://github.com/acme/app/issues/9",
        "#7\tVerify #7\t0d\thttps://github.com/acme/app/issues/7",
    ]
    assert captured.err == "" and cli.untouched()
    (call,) = cli.calls
    assert call[1].startswith("repos/acme/app/issues?state=open&labels=needs-verify") and "--paginate" in call


def test_an_empty_queue_exits_0_and_prints_nothing(cli, capsys):
    cli.pages = [[row(3, iso(1), pull_request={})]]   # only a labelled PR
    assert cli.run("--repo", "acme/app", "verify-queue") == 0
    assert capsys.readouterr().out == "" and cli.untouched()


def test_several_repositories_need_a_repo(cli, capsys):
    assert cli.run("verify-queue") == 2
    assert "pass --repo" in capsys.readouterr().err and not cli.calls
    assert cli.run("--repo", "acme/nowhere", "verify-queue") == 2
    assert cli.untouched()


def test_extra_arguments_are_invalid_usage(cli, capsys):
    assert cli.run("--repo", "acme/app", "verify-queue", "now") == 2
    assert "usage" in capsys.readouterr().err and not cli.calls


@pytest.mark.parametrize("pages", [
    "not json", [[row(1, iso(1)), "garbage"]], [[row(1, "yesterday")]], [row(1, iso(1))], [[{"number": 1}]],
])
def test_malformed_data_exits_2_with_no_rows(cli, capsys, pages):
    cli.pages = pages
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err
    assert cli.untouched()


def test_a_transient_failure_before_the_logs_exist_still_exits_2(cli, capsys, monkeypatch):
    monkeypatch.undo()   # the real pr.gh, which logs a final transient failure
    monkeypatch.setattr(bootstrap, "prepare", lambda _: pytest.fail("verify-queue prepares no state"))
    monkeypatch.setattr(pr_helpers, "sleep", lambda _: None)
    monkeypatch.setattr(pr_helpers, "call",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "HTTP 502"))
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err
    assert cli.untouched()


def test_a_transient_failure_leaves_an_existing_runner_log_untouched(cli, capsys, monkeypatch, tmp_path):
    from baton import config
    logs = config.load(tmp_path / "config.toml").paths.logs
    logs.mkdir(parents=True)
    monkeypatch.undo()   # the real pr.gh, which logs a final transient failure unless asked not to
    monkeypatch.setattr(bootstrap, "prepare", lambda _: pytest.fail("verify-queue prepares no state"))
    monkeypatch.setattr(pr_helpers, "sleep", lambda _: None)
    monkeypatch.setattr(pr_helpers, "call",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "HTTP 502"))
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err
    assert list(logs.iterdir()) == []


def test_a_date_alone_exits_2_with_no_rows(cli, capsys):
    cli.pages = [[row(1, "2026-12-01")]]
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err


def test_a_later_page_failure_with_first_page_data_exits_2_with_no_rows(cli, capsys, monkeypatch):
    """gh --paginate prints the pages it read, then exits nonzero when a later one fails."""
    def partial(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, json.dumps([[row(1, iso(1))]]), "HTTP 502 on page 2")
    monkeypatch.setattr(pr_helpers, "gh", partial)
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err


def test_a_failed_read_exits_2_with_no_rows(cli, capsys):
    cli.pages = [[row(1, iso(1))]]
    cli.fail_after = 0
    assert cli.run("--repo", "acme/app", "verify-queue") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "could not be read completely" in captured.err
