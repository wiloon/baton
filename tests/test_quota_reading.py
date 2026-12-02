"""The quota module's status read and its writers (#440): never raises, required windows only."""
import json

import pytest

from baton import quota

NOW = 1_793_000_000
HOUR = 3600


def _win(used=0.2, resets_at=NOW + 3 * HOUR, observed_at=NOW - 60, **extra):
    return dict(used=used, resets_at=resets_at, observed_at=observed_at, **extra)


def _write(tmp_path, vendor, text):
    (tmp_path / f"quota-{vendor}.json").write_text(text if isinstance(text, str) else json.dumps(text))


def _read(tmp_path, vendor="codex"):
    return quota.reading(str(tmp_path), vendor, NOW, 30)


GOOD = {"five_hour": _win(), "seven_day": _win(resets_at=NOW + 3 * 24 * HOUR)}


def test_no_file_is_unknown(tmp_path):
    got = _read(tmp_path)
    assert (got.status, got.snapshot, got.probed_at) == ("unknown", {"windows": {}}, 0)


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '"x"', "null"])
def test_unparsable_or_non_dict_file_is_invalid(tmp_path, text):
    _write(tmp_path, "codex", text)
    got = _read(tmp_path)
    assert (got.status, got.probed_at) == ("invalid", 0)


def test_windows_that_is_not_a_dict_is_invalid(tmp_path):
    _write(tmp_path, "codex", {"windows": [1]})
    assert _read(tmp_path).status == "invalid"


def test_snapshot_with_no_required_window_is_unknown(tmp_path):
    _write(tmp_path, "codex", {"windows": {"other": "x"}, "probed_at": NOW})
    assert _read(tmp_path).status == "unknown"


BAD_WINDOWS = [
    "x", dict(_win(), used=1.5), dict(_win(), used=True), dict(_win(), used=float("nan")),
    dict(_win(), resets_at=float("nan")), dict(_win(), resets_at=float("inf")),
    dict(_win(), resets_at=True), {k: v for k, v in _win().items() if k != "resets_at"},
    dict(_win(), observed_at=float("nan")), dict(_win(), observed_at=True), dict(_win(), observed_at="x"),
]


@pytest.mark.parametrize("bad", BAD_WINDOWS)
def test_one_malformed_required_window_makes_the_whole_vendor_invalid(tmp_path, bad):
    _write(tmp_path, "codex", {"windows": {**GOOD, "five_hour": bad}, "probed_at": NOW - 5})
    got = _read(tmp_path)
    assert got.status == "invalid"
    assert got.snapshot == {"windows": {}}
    assert got.probed_at == NOW - 5


def test_nan_token_in_json_is_invalid(tmp_path):
    text = json.dumps({"windows": GOOD}).replace(str(NOW + 3 * 24 * HOUR), "NaN")
    assert "NaN" in text
    _write(tmp_path, "codex", text)
    assert _read(tmp_path).status == "invalid"


def test_recent_unreset_required_windows_are_fresh(tmp_path):
    _write(tmp_path, "codex", {"windows": GOOD})
    got = _read(tmp_path)
    assert got.status == "fresh"
    assert set(got.snapshot["windows"]) == {"five_hour", "seven_day"}


def test_a_non_required_window_is_ignored_whatever_it_holds(tmp_path):
    _write(tmp_path, "claude", {"windows": {**GOOD, "seven_day_overage_included": "x"}})
    got = _read(tmp_path, "claude")
    assert got.status == "fresh"
    assert "seven_day_overage_included" not in got.snapshot["windows"]


def test_string_bookkeeping_timestamps_beside_valid_windows_stay_fresh(tmp_path):
    _write(tmp_path, "codex", {"windows": GOOD, "observed_at": "x", "probed_at": "y"})
    got = _read(tmp_path)
    assert (got.status, got.probed_at) == ("fresh", 0)


@pytest.mark.parametrize("snap", [
    {"windows": {**GOOD, "five_hour": _win(observed_at=NOW - 3600)}},
    {"windows": {**GOOD, "five_hour": _win(resets_at=NOW - 1)}},
    {"windows": {"seven_day": GOOD["seven_day"]}},
    {"windows": {**GOOD, "five_hour": {"used": 0.2, "resets_at": NOW + HOUR}}},
    {"windows": {n: _win(observed_at=NOW - 3600) for n in GOOD}, "probed_at": NOW},
    {"windows": {n: _win(observed_at=NOW - 3600) for n in GOOD}, "observed_at": NOW},
])
def test_aged_reset_or_incomplete_readings_are_stale(tmp_path, snap):
    _write(tmp_path, "codex", snap)
    assert _read(tmp_path).status == "stale"


def test_the_last_probe_attempt_is_the_finite_probed_at(tmp_path):
    _write(tmp_path, "codex", {"windows": GOOD, "probed_at": NOW - 9})
    assert _read(tmp_path).probed_at == NOW - 9


def test_cursor_requires_only_the_week(tmp_path):
    _write(tmp_path, "cursor", {"windows": {"seven_day": GOOD["seven_day"]}})
    assert _read(tmp_path, "cursor").status == "fresh"


@pytest.mark.parametrize("text", ["[1]", '"x"', '{"windows": {"five_hour": "x"}}'])
def test_writers_start_over_from_a_non_dict_or_malformed_snapshot(tmp_path, text):
    state = str(tmp_path)
    _write(tmp_path, "codex", text)
    quota.mark_probed(state, "codex", NOW)
    assert quota.load(state, "codex") == {"windows": {}, "probed_at": NOW}
    _write(tmp_path, "codex", text)
    quota.record(state, "codex", GOOD, NOW)
    assert _read(tmp_path).status == "fresh"


def test_writers_replace_a_string_timestamp_and_keep_the_saved_windows(tmp_path):
    state = str(tmp_path)
    _write(tmp_path, "codex", {"windows": GOOD, "probed_at": "x", "observed_at": "y"})
    quota.mark_probed(state, "codex", NOW)
    snap = quota.load(state, "codex")
    assert (snap["probed_at"], snap["windows"]) == (NOW, GOOD)
    _write(tmp_path, "codex", {"windows": GOOD, "observed_at": "y"})
    quota.record(state, "codex", {"five_hour": _win(used=0.5)}, NOW)
    snap = quota.load(state, "codex")
    assert snap["observed_at"] == NOW
    assert snap["windows"]["five_hour"]["used"] == 0.5
    assert snap["windows"]["seven_day"] == GOOD["seven_day"]


def test_record_keeps_only_required_windows_and_drops_saved_extras(tmp_path):
    state = str(tmp_path)
    _write(tmp_path, "claude", {"windows": {"seven_day_opus": _win()}})
    quota.record(state, "claude", {**GOOD, "seven_day_overage_included": _win()}, NOW)
    assert set(quota.load(state, "claude")["windows"]) == {"five_hour", "seven_day"}


def test_a_valid_probe_attempt_survives_a_record_over_an_invalid_snapshot(tmp_path):
    state = str(tmp_path)
    _write(tmp_path, "codex", {"windows": {"five_hour": "x"}, "probed_at": NOW - 7})
    quota.record(state, "codex", GOOD, NOW)
    assert quota.load(state, "codex")["probed_at"] == NOW - 7
