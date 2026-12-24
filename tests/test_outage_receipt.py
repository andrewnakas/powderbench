"""The December 2026 outage list counts a file by GitHub's receipt time, only
for the listed version and only before the cutoff."""

import hashlib
from datetime import date, datetime, timedelta, timezone

import pytest

from powderbench import rounds
from powderbench.leagues import get_league

CUTOFF = datetime(2026, 12, 13, 0, 5, tzinfo=timezone.utc)


@pytest.fixture
def sub(tmp_path, monkeypatch):
    monkeypatch.setattr(rounds, "data_dir", lambda: tmp_path)
    p = tmp_path / "team.csv"
    p.write_text("station_id,horizon_h,snowfall_in\nA,24,1.0\n")
    return p


def _list(tmp_path, sub, received):
    sha = hashlib.sha256(sub.read_bytes()).hexdigest()
    (tmp_path / rounds.OUTAGE_FILE).write_text(
        "league,round,team,pr,commit,received_utc,sha256\n"
        f"stations,2026-12-13,team,1,abc,{received.isoformat()},{sha}\n")


def _get(sub, d=date(2026, 12, 13)):
    return rounds.outage_receipt(get_league("stations"), d, sub, CUTOFF)


def test_listed_file_received_in_time_counts(tmp_path, sub):
    assert _get(sub) is None  # no list at all
    _list(tmp_path, sub, CUTOFF - timedelta(hours=1))
    assert _get(sub)["pr"] == "1"
    assert _get(sub, date(2026, 12, 14)) is None  # another round


def test_received_after_the_cutoff_does_not_count(tmp_path, sub):
    _list(tmp_path, sub, CUTOFF + timedelta(minutes=1))
    assert _get(sub) is None


def test_a_changed_file_does_not_count(tmp_path, sub):
    _list(tmp_path, sub, CUTOFF - timedelta(hours=1))
    sub.write_text("station_id,horizon_h,snowfall_in\nA,24,9.0\n")
    assert _get(sub) is None
