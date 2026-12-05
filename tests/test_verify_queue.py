"""The needs-verify queue pauses pickup and alerts the owner (ADR 0032, decision 7), through the
production tick (`Tick.run` / `Tick.work`) with the fake `gh` and the queue fixture of test_tick."""
import json

import pytest

from baton import notify, tick
from test_tick import (VERIFY_HEAD, ctx, env, issue, label_event, label_history, numbered,  # noqa: F401
                       queue)

REAL_NOTIFY = notify.notify
QUEUE = VERIFY_HEAD + "&per_page=100"
LIMIT = {"NEEDS_VERIFY_LIMIT": "2"}


def verify_queue(ctx, count):
    """COUNT open needs-verify issues; None: the read fails."""
    ctx.gh.fails.discard(QUEUE)
    if count is None:
        ctx.gh.fails.add(QUEUE)
    else:
        ctx.gh.answers[QUEUE] = [[{"number": n, "title": f"Verify #{n}", "created_at": "2026-12-01T09:00:00Z",
                                   "html_url": f"https://github.com/owner/app/issues/{n}"}
                                  for n in range(100, 100 + count)]]


def serve_child(ctx, *, assign="", no_new=False):
    t = ctx.make(**LIMIT)
    t.env.runtime.assign_issue = assign
    t.env.runtime.no_new_issue = no_new
    t.env.runtime.serve_child = True
    return t


@pytest.mark.parametrize("count, started", [(1, ["dev 12"]), (2, []), (3, []), (None, [])])
def test_a_plain_tick_starts_a_new_issue_only_below_the_limit(ctx, queue, count, started):
    queue.setup(ready=numbered((12,)))
    verify_queue(ctx, count)
    ctx.make(**LIMIT).run()
    assert queue.ran == started


@pytest.mark.parametrize("count, started", [(1, ["dev 20"]), (2, []), (None, [])])
def test_a_new_p0_issue_waits_at_the_limit_too(ctx, queue, count, started):
    queue.setup(ready=numbered((20, "P0")), p0=[20])
    verify_queue(ctx, count)
    ctx.make(**LIMIT).run()
    assert queue.ran == started


@pytest.mark.parametrize("count, started", [(1, ["dev 12"]), (2, []), (None, [])])
def test_a_serve_assignment_made_before_the_count_rose_starts_nothing_at_the_limit(ctx, queue, count, started):
    queue.setup(ready=numbered((12,)))
    verify_queue(ctx, count)
    serve_child(ctx, assign="12").work()
    assert queue.ran == started


def test_a_housekeeping_turn_starts_no_p0_at_the_limit(ctx, queue):
    queue.setup(ready=numbered((20, "P0")), p0=[20])
    verify_queue(ctx, 2)
    serve_child(ctx, no_new=True).work()
    assert queue.ran == []


def test_a_fresh_manual_start_at_the_limit_exits_2_and_says_why(ctx, queue, capsys):
    queue.setup()
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}], "author": {"login": "owner"}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = lambda args: "" if "--head" in args else []
    verify_queue(ctx, 2)
    assert ctx.make("7", **LIMIT).run() == 2
    assert queue.ran == []
    assert "#7 not started: the needs-verify queue of owner/app is at 2 of 2" in capsys.readouterr().err
    verify_queue(ctx, None)
    assert ctx.make("7", **LIMIT).run() == 2
    assert "cannot be read" in capsys.readouterr().err
    verify_queue(ctx, 1)
    ctx.make("7", **LIMIT).run()
    assert queue.ran == ["dev 7"]


@pytest.mark.parametrize("count", [2, None])
def test_in_flight_work_goes_on_at_the_limit_or_without_a_count(ctx, queue, count):
    queue.setup(ready=numbered((12,)), wip=[5], prs=[(11, 5)])
    queue.checkpoint(11, 5)
    verify_queue(ctx, count)
    ctx.make(**LIMIT).run()
    assert queue.ran == ["review 11"]


def test_pending_pr_work_goes_on_at_the_limit(ctx, queue):
    queue.setup(ready=numbered((12,)), wip=[6], prs=[(13, 6)], fix=[(13, 6)])
    queue.push(13, 6)
    verify_queue(ctx, 2)
    ctx.make(**LIMIT).run()
    assert queue.ran == ["push 13"]


def test_a_pending_pr_opening_goes_on_at_the_limit(ctx, queue):
    queue.setup(ready=numbered((12,)))
    ctx.path("pr-opening-14.json").write_text("{}")
    verify_queue(ctx, 2)
    ctx.make(**LIMIT).run()
    assert queue.ran == ["opening"]


@pytest.mark.parametrize("count", [2, None])
def test_a_pending_spec_resume_reaches_dev_at_the_limit(ctx, queue, monkeypatch, count):
    queue.setup(ready=numbered((12,)))
    queue.spec(5)
    monkeypatch.setattr(tick.Tick, "spec_loop", lambda self, n: True)
    verify_queue(ctx, count)
    ctx.make(**LIMIT).run()
    assert queue.ran == ["dev 5"]


def test_the_reason_is_logged_once_per_tick(ctx, queue):
    queue.setup(ready=numbered((12,), (13,)))
    verify_queue(ctx, 2)
    ctx.make(**LIMIT).run()
    assert ctx.log().count("needs-verify queue at 2 of 2; starting no new issue") == 1
    verify_queue(ctx, None)
    ctx.make(**LIMIT).run()
    assert ctx.log().count("needs-verify queue unreadable; starting no new issue") == 1


def test_the_reason_is_logged_once_when_a_stale_wip_release_refreshes_the_queue(ctx, queue):
    queue.setup(ready=numbered((12,)), wip=[5])
    verify_queue(ctx, 2)
    ctx.make(**LIMIT).run()
    assert ctx.log().count("needs-verify queue at 2 of 2; starting no new issue") == 1


@pytest.mark.parametrize("later", [3, None])
def test_the_reason_is_logged_once_when_the_count_changes_while_blocked(ctx, queue, monkeypatch, later):
    """A per-tick flag, not the message text: 2→3 or at-limit then unavailable still logs once."""
    queue.setup(ready=numbered((12,)), wip=[5])
    verify_queue(ctx, 2)
    monkeypatch.setattr(tick.Tick, "release_stale", lambda self, issue: verify_queue(ctx, later))
    ctx.make(**LIMIT).run()
    assert queue.ran == []
    assert ctx.log().count("starting no new issue") == 1
    assert "needs-verify queue at 2 of 2; starting no new issue" in ctx.log()


def manual_start_at_the_limit(ctx, queue, journal):
    queue.setup()
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}], "author": {"login": "owner"}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = lambda args: "" if "--head" in args else []
    ctx.path("dev-interrupted-7.json").write_text(journal)
    verify_queue(ctx, 2)
    return ctx.make("7", **LIMIT).run()


def test_an_empty_recovery_journal_does_not_exempt_a_manual_start_at_the_limit(ctx, queue):
    assert manual_start_at_the_limit(ctx, queue, "[]") == 2
    assert queue.ran == []


SAVED_RECOVERY = json.dumps([{"kind": "interrupted", "vendor": "claude", "log": "x.log"}])


def test_a_saved_recovery_journal_resumes_at_the_limit(ctx, queue):
    manual_start_at_the_limit(ctx, queue, SAVED_RECOVERY)
    assert queue.ran == ["dev 7"]


def test_an_invalid_recovery_journal_resumes_at_the_limit(ctx, queue):
    manual_start_at_the_limit(ctx, queue, "not json")
    assert queue.ran == ["dev 7"]


# --- the alert: a marker in the repository state directory ----------------------------------------------
@pytest.fixture
def alerts(ctx, queue, monkeypatch):
    sent = []

    def record(title, text="", strict=False):
        sent.append((title, text))
        notify.log(title)
    monkeypatch.setattr(tick.notify, "notify", record)
    queue.setup(ready=numbered((12,)))

    def housekeep(count):
        verify_queue(ctx, count)
        serve_child(ctx, no_new=True).run()
    ctx.housekeep, ctx.sent = housekeep, sent
    return ctx


def test_the_alert_goes_out_once_with_the_count_limit_and_command(alerts):
    alerts.housekeep(2)
    (title, text), = alerts.sent
    assert "2 of 2" in title and "python -m baton --repo owner/app verify-queue" in text
    alerts.housekeep(3)
    alerts.housekeep(2)
    assert len(alerts.sent) == 1
    assert alerts.path("verify-queue-alert").exists()


def test_a_failed_send_counts_as_the_attempt(alerts, monkeypatch):
    def failing(title, text="", strict=False):
        alerts.sent.append(title)
        raise OSError("telegram down")
    monkeypatch.setattr(tick.notify, "notify", failing)
    alerts.housekeep(2)
    alerts.housekeep(2)
    assert len(alerts.sent) == 1
    assert "needs-verify alert not sent" in alerts.log()


def test_the_marker_is_written_before_the_send(alerts, monkeypatch):
    seen = []
    monkeypatch.setattr(tick.notify, "notify",
                        lambda title, text="", strict=False: seen.append(alerts.path("verify-queue-alert").exists()))
    alerts.housekeep(2)
    assert seen == [True]


def test_an_unreadable_count_keeps_the_marker_and_the_pause(alerts):
    alerts.housekeep(2)
    alerts.housekeep(None)
    assert alerts.path("verify-queue-alert").exists()
    alerts.housekeep(2)
    assert len(alerts.sent) == 1


def test_a_count_below_the_limit_rearms_the_alert(alerts):
    alerts.housekeep(2)
    alerts.housekeep(1)
    assert not alerts.path("verify-queue-alert").exists()
    alerts.housekeep(2)
    assert len(alerts.sent) == 2


def test_a_plain_tick_alerts_too(alerts):
    verify_queue(alerts, 2)
    alerts.make(**LIMIT).run()
    assert len(alerts.sent) == 1


def test_a_rejected_telegram_send_is_logged_and_keeps_the_marker(alerts, monkeypatch):
    """The real notify helper over a fake HTTP answer: Telegram refuses the message (HTTP 400)."""
    import urllib.error
    import urllib.request
    monkeypatch.setattr(notify, "notify", REAL_NOTIFY)
    monkeypatch.setattr(notify, "configured", lambda: True)
    monkeypatch.setattr(notify, "credentials", lambda: {"TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"})
    monkeypatch.setattr(notify, "topic", lambda: [])
    monkeypatch.setattr(notify.time, "sleep", lambda _: None)
    tries = []

    def refuse(request, timeout=None):
        tries.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    alerts.housekeep(2)
    assert tries and "needs-verify alert not sent: Telegram did not accept it" in alerts.log()
    assert alerts.path("verify-queue-alert").exists()
    count = len(tries)
    alerts.housekeep(2)
    assert len(tries) == count   # the marker keeps the attempt spent


def test_a_tick_that_files_a_verification_issue_cannot_start_one_on_the_old_count(ctx, queue, monkeypatch):
    queue.setup(ready=numbered((12,)))
    verify_queue(ctx, 1)
    monkeypatch.setattr(tick.Tick, "file_merged_follow_ups", lambda self: verify_queue(ctx, 2))
    ctx.make(**LIMIT).run()
    assert queue.ran == []


def test_releasing_a_stale_merge_that_fills_the_queue_pauses_the_pickup(ctx, queue, monkeypatch):
    queue.setup(ready=numbered((12,)), wip=[5])
    verify_queue(ctx, 1)
    monkeypatch.setattr(tick.Tick, "release_stale", lambda self, issue: verify_queue(ctx, 2))
    ctx.make(**LIMIT).run()
    assert queue.ran == []


@pytest.mark.parametrize("count", [2, None])
def test_an_explicit_resume_of_a_saved_dev_recovery_runs_at_the_limit(ctx, queue, count):
    queue.setup()
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}], "author": {"login": "owner"}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = lambda args: "" if "--head" in args else []
    ctx.path("dev-interrupted-7.json").write_text(SAVED_RECOVERY)
    verify_queue(ctx, count)
    ctx.make("7", **LIMIT).run()
    assert queue.ran == ["dev 7"]
