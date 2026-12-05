"""baton.log_retention (#599): daily runner logs and per-run logs under age and size limits, through
the housekeeping entry point `sweep` that `tick.housekeeping` calls under its lock."""
import datetime
import fcntl
import gzip
import os
from pathlib import Path

import pytest

from baton import log_retention
from baton.config import LogRetention
from conftest import flocked

NOW = datetime.datetime(2026, 12, 5, 12, 0, 0)
DAY = 86400


def put(path, text="x" * 10, age_days=None, *, binary=False):
    """A file whose mtime is AGE_DAYS before NOW (default: two days, past the grace period)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if binary else text.encode())
    stamp = NOW.timestamp() - (age_days if age_days is not None else 2) * DAY
    os.utime(path, (stamp, stamp))
    return path


def run_name(days_ago, tag="issue-1-dev-1", hour=10):
    day = (NOW - datetime.timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0)
    return f"{day:%Y-%m-%d-%H%M%S}-{tag}"


@pytest.fixture
def host(tmp_path):
    (tmp_path / "state").mkdir()
    return tmp_path / "logs", tmp_path / "state"


def sweep(host, **limits):
    logs, state = host
    logs.mkdir(exist_ok=True)
    return log_retention.sweep(logs, state, LogRetention(**limits), NOW)


def test_daily_logs_are_compressed_before_yesterday_and_expire_after_90_days(host):
    logs, _ = host
    put(logs / "runner-2026-12-05.log", "today\n")
    put(logs / "runner-2026-12-04.log", "yesterday\n")
    put(logs / "runner-2026-12-03.log", "older\n")
    put(logs / "runner-2026-09-06.log", "ninety days old\n")     # the cut is strictly older than 90 days
    put(logs / "runner-2026-09-05.log", "expired\n")
    put(logs / "runner-2026-01-01.log.gz", gzip.compress(b"gone\n"), binary=True)
    put(logs / "runner.log", "legacy\n", age_days=400)
    sweep(host)
    assert (logs / "runner-2026-12-05.log").read_text() == "today\n"
    assert (logs / "runner-2026-12-04.log").read_text() == "yesterday\n"
    assert not (logs / "runner-2026-12-03.log").exists()
    assert gzip.decompress((logs / "runner-2026-12-03.log.gz").read_bytes()) == b"older\n"
    assert gzip.decompress((logs / "runner-2026-09-06.log.gz").read_bytes()) == b"ninety days old\n"
    assert not (logs / "runner-2026-09-05.log").exists() and not (logs / "runner-2026-09-05.log.gz").exists()
    assert not (logs / "runner-2026-01-01.log.gz").exists()
    assert (logs / "runner.log").read_text() == "legacy\n"      # the legacy file is never touched


def test_a_run_older_than_the_age_goes_with_its_artifacts_and_a_young_one_stays(host):
    logs, _ = host
    repo = logs / "acme" / "app"
    old, young = run_name(100), run_name(10)
    put(repo / f"{old}.log", "old")
    put(repo / f"{old}-artifacts" / "trace" / "a.zip", "zip")
    put(repo / f"{young}.log", "young")
    put(repo / f"{young}-artifacts" / "b.png", "png")
    put(logs / f"{old}.jsonl", "shared")
    sweep(host)
    assert sorted(path.name for path in repo.iterdir()) == [f"{young}-artifacts", f"{young}.log.gz"]
    assert not list(logs.glob("2026-0*"))


def test_artifacts_whose_log_is_already_gone_expire_on_their_own_run_time(host):
    logs, _ = host
    repo = logs / "acme" / "app"
    old = run_name(100)
    put(repo / f"{old}-artifacts" / "t.zip", "zip")
    put(repo / f"{run_name(5)}-artifacts" / "t.zip", "zip")
    sweep(host)
    assert [path.name for path in repo.iterdir()] == [f"{run_name(5)}-artifacts"]


def test_a_retry_suffix_is_part_of_the_run_key(host):
    logs, _ = host
    first, retry = run_name(100, "issue-1-dev-1"), run_name(100, "issue-1-dev-1-2")
    put(logs / f"{first}.log", "a")
    put(logs / f"{retry}.log", "b")
    put(logs / f"{retry}-artifacts" / "f", "c")
    sweep(host)
    assert list(logs.iterdir()) == []


def test_text_and_jsonl_logs_over_seven_days_are_compressed_in_place_and_artifacts_are_not(host):
    logs, _ = host
    repo = logs / "acme" / "app"
    name, fresh = run_name(8), run_name(3)
    put(repo / f"{name}.log", "text\n" * 20)
    put(repo / f"{name}-artifacts" / "t.txt", "keep")
    put(repo / f"{fresh}.jsonl", "{}\n")
    sweep(host)
    assert not (repo / f"{name}.log").exists()
    assert gzip.decompress((repo / f"{name}.log.gz").read_bytes()) == b"text\n" * 20
    assert (repo / f"{name}-artifacts" / "t.txt").read_text() == "keep"
    assert (repo / f"{fresh}.jsonl").exists()
    assert not list(repo.glob("*.tmp"))


def test_an_already_published_gzip_is_handled_on_the_next_pass(host):
    logs, _ = host
    name = run_name(8)
    put(logs / f"{name}.log", "complete\n")
    put(logs / f"{name}.log.gz", gzip.compress(b"complete\n"), binary=True)       # renamed in, plain not yet unlinked
    other = run_name(9)
    put(logs / f"{other}.log", "whole\n")
    put(logs / f"{other}.log.gz", gzip.compress(b"who"), binary=True)             # a gzip that does not hold the plain file
    sweep(host)
    assert not (logs / f"{name}.log").exists() and gzip.decompress((logs / f"{name}.log.gz").read_bytes()) == b"complete\n"
    assert gzip.decompress((logs / f"{other}.log.gz").read_bytes()) == b"whole\n" and not (logs / f"{other}.log").exists()


def test_a_failed_compression_leaves_the_plain_log_and_the_sweep_continues(host, monkeypatch):
    logs, _ = host
    first, second = run_name(9, "a"), run_name(8, "b")
    put(logs / f"{first}.log", "one")
    put(logs / f"{second}.log", "two")
    real = os.replace

    def broken(source, target, *a, **k):
        if str(target).endswith(f"{first}.log.gz"):
            raise OSError("disk full")
        return real(source, target, *a, **k)
    monkeypatch.setattr(log_retention.os, "replace", broken)
    report = sweep(host)
    assert (logs / f"{first}.log").read_text() == "one" and not (logs / f"{first}.log.gz").exists()
    assert (logs / f"{second}.log.gz").exists()
    assert any("disk full" in line for line in report)


def test_the_size_cap_evicts_the_oldest_eligible_runs_first_across_directories(host):
    logs, _ = host
    names = [run_name(d, f"t{d}") for d in (5, 4, 3, 2)]
    put(logs / f"{names[0]}.log", "a" * 100)                    # oldest, shared root
    put(logs / "acme" / "app" / f"{names[1]}.log", "b" * 100)
    put(logs / "gone" / "repo" / f"{names[2]}.log", "c" * 100)   # not a configured repository
    put(logs / "acme" / "app" / f"{names[3]}.log", "d" * 100)
    report = sweep(host, max_total_bytes=250)
    assert not (logs / f"{names[0]}.log").exists() and not (logs / "acme/app" / f"{names[1]}.log").exists()
    assert (logs / "gone/repo" / f"{names[2]}.log").exists() and (logs / "acme/app" / f"{names[3]}.log").exists()
    assert report == ["log retention: removed 2 runs over the size cap"]


def test_runs_within_the_limits_are_preserved(host):
    logs, _ = host
    put(logs / f"{run_name(1)}.log", "a" * 100)
    assert sweep(host, max_total_bytes=1000) == []
    assert (logs / f"{run_name(1)}.log").exists()


def test_protected_files_count_toward_the_cap_and_an_excess_is_reported(host):
    logs, _ = host
    put(logs / "runner.log", "L" * 500, age_days=300)
    put(logs / "guard.log", "G" * 100)
    put(logs / "notes.txt", "N" * 100)
    put(logs / f"{run_name(2)}.log", "r" * 100)
    report = sweep(host, max_total_bytes=600)
    assert not (logs / f"{run_name(2)}.log").exists()           # evicted: the protected 700 bytes alone exceed the cap
    assert {"runner.log", "guard.log", "notes.txt"} <= {path.name for path in logs.iterdir()}
    assert any("700 bytes" in line and "600" in line for line in report)


def test_a_run_a_writer_may_still_use_is_skipped_even_with_an_old_mtime(host):
    logs, state = host
    old = run_name(200, "x")
    held, free = logs / "acme" / "app", logs / "acme" / "other"
    put(held / f"{old}.log", "held")
    put(free / f"{old}.log", "free")
    probe = f"{run_name(200, 'quota-probe-claude')}.jsonl"
    put(logs / probe, "probing")
    put(logs / f"{run_name(200, 'quota-probe-codex')}.jsonl", "idle")
    with flocked(state / "repos" / "acme" / "app" / "lock", fcntl.LOCK_EX), \
            flocked(state / "quota-probes" / "claude.lock", fcntl.LOCK_EX):
        sweep(host)
    assert (held / f"{old}.log").exists() and not (free / f"{old}.log").exists()
    assert (logs / probe).exists() and not list(logs.glob("*codex*"))


def test_the_nightly_lock_also_protects_a_repository(host):
    logs, state = host
    old = run_name(200)
    put(logs / "acme" / "app" / f"{old}.log", "held")
    with flocked(state / "repos" / "acme" / "app" / "nightly.lock", fcntl.LOCK_EX):
        sweep(host)
    assert (logs / "acme" / "app" / f"{old}.log").exists()


def test_a_standalone_verifier_holding_the_logs_directory_protects_its_runs(host):
    logs, _ = host
    old = run_name(200)
    put(logs / f"{old}.log", "verifying")
    with flocked(logs / ".verify.lock", fcntl.LOCK_SH):
        sweep(host)
    assert (logs / f"{old}.log").exists()


def test_a_recently_modified_run_gets_a_day_of_grace(host):
    logs, _ = host
    old = run_name(200)
    put(logs / f"{old}.log", "quiet hook", age_days=0.5)
    put(logs / f"{old}-artifacts" / "t", "still written", age_days=0.1)
    sweep(host)
    assert (logs / f"{old}.log").exists() and (logs / f"{old}-artifacts").exists()


def test_a_partial_removal_is_finished_by_a_later_pass_and_a_filesystem_error_is_reported(host, monkeypatch):
    logs, _ = host
    old = run_name(200)
    put(logs / f"{old}.log", "log")
    put(logs / f"{old}-artifacts" / "t", "art")
    real = Path.unlink

    def broken(self, *a, **k):
        if self.name == f"{old}.log":
            raise PermissionError("denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", broken)
    report = sweep(host)
    assert any("denied" in line for line in report)
    monkeypatch.undo()
    sweep(host)
    assert list(logs.iterdir()) == []


def test_unrecognized_files_and_the_legacy_log_are_never_evicted(host):
    logs, _ = host
    put(logs / "notes.txt", "n" * 50, age_days=500)
    put(logs / "2026-13-99-bad.log", "n" * 50, age_days=500)
    put(logs / "guard.log", "g" * 50, age_days=500)
    sweep(host, max_age_days=1, max_total_bytes=1)
    assert sorted(path.name for path in logs.iterdir()) == ["2026-13-99-bad.log", "guard.log", "notes.txt"]


from test_digest import host as tick_host    # noqa: E402  the housekeeping harness (a two-repository config)


def test_housekeeping_runs_the_sweep_and_reports_what_it_removed(tick_host):
    h = tick_host.build()
    logs = h.config.paths.logs
    old = datetime.datetime.fromtimestamp(h.now) - datetime.timedelta(days=200)
    name = f"{old:%Y-%m-%d-%H%M%S}-issue-1-dev-1"
    stale = h.now - 199 * DAY
    for path in (logs / "gone" / "repo" / f"{name}.log", logs / "gone" / "repo" / f"{name}-artifacts" / "t"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale")
        os.utime(path, (stale, stale))
    h.housekeeping()
    assert list((logs / "gone" / "repo").iterdir()) == []
    daily = next(logs.glob("runner-*.log"))
    assert "log retention: removed 1 runs older than 90 days" in daily.read_text()


def test_two_old_probe_logs_of_one_vendor_are_both_removed_with_an_unlocked_lock_file_on_disk(host):
    logs, state = host
    for days in (200, 150):
        put(logs / f"{run_name(days, 'quota-probe-claude')}.jsonl", "probe")
    (state / "quota-probes").mkdir()
    (state / "quota-probes" / "claude.lock").touch()
    sweep(host)
    assert not list(logs.glob("*quota-probe*"))


def test_a_directory_this_pass_skips_does_not_keep_the_other_lock_it_took(host, monkeypatch):
    logs, state = host
    old = run_name(200)
    put(logs / "acme" / "app" / f"{old}.log", "held")
    put(logs / "acme" / "other" / f"{old}.log", "free")
    work = state / "repos" / "acme" / "app" / "lock"
    work.parent.mkdir(parents=True)
    work.touch()
    real = log_retention._remove
    during = []

    def probe(run):
        try:
            with flocked(work, fcntl.LOCK_EX | fcntl.LOCK_NB):
                during.append("free")
        except OSError:
            during.append("held")
        real(run)
    monkeypatch.setattr(log_retention, "_remove", probe)
    with flocked(state / "repos" / "acme" / "app" / "nightly.lock", fcntl.LOCK_EX):
        sweep(host)
    assert during == ["free"]


def test_age_cuts_use_the_whole_timestamp_not_whole_days(host):
    logs, _ = host
    just_over, just_under = run_name(90, "a"), run_name(90, "b", hour=13)
    put(logs / f"{just_over}.log", "x")
    put(logs / f"{just_under}.log", "x")
    week_over, week_under = run_name(7, "c"), run_name(7, "d", hour=13)
    put(logs / f"{week_over}.log", "x")
    put(logs / f"{week_under}.log", "x")
    sweep(host)
    names = {path.name for path in logs.iterdir()}
    assert f"{just_over}.log" not in names and f"{just_over}.log.gz" not in names
    assert f"{just_under}.log.gz" in names
    assert f"{week_over}.log.gz" in names and f"{week_under}.log" in names


def test_a_log_that_cannot_be_compressed_still_counts_toward_the_size_cap(host, monkeypatch):
    logs, _ = host
    name = run_name(10)
    put(logs / f"{name}.log", "x" * 1000)

    def broken(path):
        raise PermissionError("denied")
    monkeypatch.setattr(log_retention, "_compress", broken)
    report = sweep(host, max_total_bytes=100)
    assert not (logs / f"{name}.log").exists()
    assert any("denied" in line for line in report)


def test_a_sweep_that_fails_does_not_stop_housekeeping(tick_host, monkeypatch):
    from baton import tick
    monkeypatch.setattr(tick.log_retention, "sweep", lambda *a: 1 / 0)
    h = tick_host.build()
    h.housekeeping()
    assert "log retention failed: ZeroDivisionError" in next(h.config.paths.logs.glob("runner-*.log")).read_text()
