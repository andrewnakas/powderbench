"""NOHRSC daily snowfall reports: both file formats, the window-day rule, QC."""

from datetime import date, datetime, timedelta, timezone

import pandas as pd

from powderbench.networks import nohrsc

NEW = """! THESE DATA ARE UNOFFICIAL AND PROVISIONAL
Station_Id|Name|Latitude|Longitude|Elevation|Physical_Element|DateTime_Report(UTC)|Amount|Amount_Units|Duration|Duration_Units|Zip_Code|
MT-GN-11|BOZEMAN 1.5 SSE, MT|45.65780|-111.02720|4931 feet|snowfall|2026-11-28 14:00|1.800|in|24.000|hours|59715|
BZEM8|BOZEMAN MONTANA STATE UNIV|45.66220|-111.04640|4938 feet|snowfall|2026-11-27 23:00|0.000|in|24.000|hours|59717|
BZEM8|BOZEMAN MONTANA STATE UNIV|45.66220|-111.04640|4938 feet|snowfall|2026-11-27 23:00|0.000|in|6.000|hours|59717|
XX-YY-1|SOMEWHERE|45.0|-111.0|5000 feet|snow_depth|2026-11-28 14:00|20.000|in|0.000|hours|59715|
"""
OLD = """Station_Id|Name|Elevation|Physical_Element|DateTime_Report(UTC)|Amount|Amount_Units|Duration|Duration_Units|
DLH|DULUTH, MN|1427 feet|snowfall|2005-12-15 00|10.10|in|24.0|hours|
"""
MST = timezone(timedelta(hours=-7))


def test_parse_reads_both_formats_by_header():
    new = nohrsc.parse(NEW)
    assert list(new["id"]) == ["MT-GN-11", "BZEM8", "BZEM8"]  # snow depth skipped
    assert new.loc[0, "amount_in"] == 1.8 and new.loc[0, "lat"] == 45.6578
    old = nohrsc.parse(OLD)
    assert old.loc[0, "id"] == "DLH" and old.loc[0, "time_utc"] == "2005-12-15 00:00"
    assert pd.isna(old.loc[0, "lat"]) and old.loc[0, "elev_ft"] == 1427


def test_assign_day_morning_evening_and_noon():
    # 07:00 MST read -> the day before, 17 h of it
    assert nohrsc.assign_day(datetime(2026, 11, 28, 14, tzinfo=timezone.utc), MST) == (date(2026, 11, 27), 17)
    # 16:00 MST read -> the same day, 16 h of it
    assert nohrsc.assign_day(datetime(2026, 11, 27, 23, tzinfo=timezone.utc), MST) == (date(2026, 11, 27), 16)
    # noon read splits the window 12/12 -> under MIN_OVERLAP_H
    assert nohrsc.assign_day(datetime(2026, 11, 28, 19, tzinfo=timezone.utc), MST)[1] < nohrsc.MIN_OVERLAP_H


def test_daily_assigns_days_and_flags(monkeypatch):
    raw = pd.DataFrame([
        ("a", "A", 45.0, -111.0, 5000, "2026-01-11 14:00", 5.0, 24.0),  # 07 MST -> Jan 10
        ("b", "B", 45.0, -111.0, 5000, "2026-01-11 00:00", 3.0, 24.0),  # 17 MST Jan 10 -> Jan 10
        ("c", "C", 45.0, -111.0, 5000, "2026-01-10 19:00", 2.0, 24.0),  # noon -> dropped
        ("d", "D", 45.0, -111.0, 5000, "2026-01-11 14:00", 4.0, 24.0),  # two reports disagree
        ("d", "D", 45.0, -111.0, 5000, "2026-01-11 15:00", 6.0, 24.0),
        ("e", "E", 45.0, -111.0, 5000, "2026-01-11 14:00", 60.0, 24.0),  # implausible
        ("f", "F", 45.0, -111.0, 5000, "2026-01-11 14:00", 9.0, 6.0),  # 6 h report ignored
    ], columns=nohrsc.COLS)
    monkeypatch.setattr(nohrsc, "fetch_reports", lambda b, e, ids=None: raw)
    ids = [f"{x}:MT:NOHRSC" for x in "abcdef"]
    out = nohrsc.daily(ids, date(2026, 1, 10), date(2026, 1, 10), {i: MST for i in ids}).set_index("station_id")
    assert out.loc["a:MT:NOHRSC", "snow24"] == 5.0 and out.loc["b:MT:NOHRSC", "snow24"] == 3.0
    assert out.loc["c:MT:NOHRSC", "qc_flag"] == nohrsc.QC_OFF_HOUR
    assert out.loc["d:MT:NOHRSC", "qc_flag"] == nohrsc.QC_CONFLICT
    assert out.loc["e:MT:NOHRSC", "qc_flag"] == "implausible_jump"
    assert out.loc["f:MT:NOHRSC", "qc_flag"] == "missing"
    assert out["valid"].sum() == 2


def test_nohrsc_league_runs_openmeteo_on_featured_only():
    from powderbench.leagues import get_league
    from powderbench.stations import station_ids

    lg = get_league("nohrsc")
    assert lg.openmeteo_featured_only and lg.resolve_after_days == 4
    assert not get_league("observers").openmeteo_featured_only
    assert 0 < len(station_ids("nohrsc", featured_only=True)) < 200 < len(station_ids("nohrsc"))
