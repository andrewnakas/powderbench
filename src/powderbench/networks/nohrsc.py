"""NOAA NOHRSC daily snowfall reports: measured new snow from CoCoRaHS
observers and NWS cooperative observers, collected same-day by the National
Operational Hydrologic Remote Sensing Center. Public domain (US government
work; CoCoRaHS data CC BY 3.0, attributed in docs/DATA.md). Provisional: NOHRSC
marks the reports "unofficial and provisional"; GHCN-Daily (networks/ghcnd.py)
is the quality-controlled copy that arrives days later.

Files: https://www.nohrsc.noaa.gov/nsa/discussions_text/National/snowfall/
<YYYYMM>/snowfall_<YYYYMMDDHH>_e.txt, every 6 h, each holding the reports
received in the 24 h before HH UTC; the 00 UTC file of each day therefore
covers every report once. Archive since 2005-12.

Observation-day alignment comes from each report itself, not a fitted offset:
every report carries the UTC time its 24 h window ended. In the station's local
time a window ending at hour e covers e hours of that day and 24 - e of the day
before. A report is assigned to the day holding at least MIN_OVERLAP_H of its
window (most observers read at 06-08 local: the day before); windows ending
near noon split a storm across two days and are dropped (qc "off_hour").
Only 24 h reports are used (6 h and multi-day reports are skipped).
"""

from __future__ import annotations

import csv
import gzip
import io
import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

from .. import truth
from ..stations import data_dir

log = logging.getLogger(__name__)

URL = "https://www.nohrsc.noaa.gov/nsa/discussions_text/National/snowfall/{ym}/snowfall_{ymd}00_e.txt"
UA = {"User-Agent": "PowderBench/0.1 (+https://powderbench.com)"}
TIMEOUT = 120
RETRIES = 5
PAUSE_S = 0.5
FIRST_DAY = date(2005, 12, 1)
CACHE_AFTER_DAYS = 3  # NOHRSC files are final once a few days old
MIN_OVERLAP_H = 14

QC_OFF_HOUR = "off_hour"
QC_CONFLICT = "conflicting_reports"

COLS = ["id", "name", "lat", "lon", "elev_ft", "time_utc", "amount_in", "duration_h"]


def nohrsc_id(station_id: str) -> str:
    """PowderBench id '<NOHRSC id>:<ST>:NOHRSC' -> NOHRSC id."""
    return station_id.split(":")[0]


def _cache_path(day: date) -> Path:
    return data_dir() / "cache" / "nohrsc" / f"{day:%Y%m%d}.csv.gz"


def parse(text: str) -> pd.DataFrame:
    """One NOHRSC file -> rows of snowfall reports (COLS). Columns are read by
    header name: files before ~2007 have no coordinates and hour-only times."""
    rows, hdr = [], None
    for r in csv.reader(io.StringIO(text), delimiter="|"):
        if not r or r[0].startswith("!"):
            continue
        if r[0] == "Station_Id":
            hdr = {k: i for i, k in enumerate(r)}
            continue
        if hdr is None:
            continue

        def g(k: str) -> str:
            i = hdr.get(k)
            return r[i] if i is not None and i < len(r) else ""

        if g("Physical_Element") != "snowfall":
            continue
        tm = g("DateTime_Report(UTC)")
        if len(tm) == 13:
            tm += ":00"
        try:
            rows.append((r[0], g("Name"), float(g("Latitude") or "nan"), float(g("Longitude") or "nan"),
                         float(g("Elevation").replace("feet", "").strip() or "nan"),
                         tm, float(g("Amount")), float(g("Duration"))))
        except ValueError:
            continue
    return pd.DataFrame(rows, columns=COLS)


def fetch_file(day: date) -> pd.DataFrame:
    """The reports received in the 24 h before `day` 00 UTC (cached once final)."""
    cache = _cache_path(day)
    if cache.exists():
        return pd.read_csv(cache)
    url = URL.format(ym=f"{day:%Y%m}", ymd=f"{day:%Y%m%d}")
    text = None
    for attempt in range(RETRIES):
        try:
            resp = requests.get(url, timeout=TIMEOUT, headers=UA)
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            text = resp.content.decode("latin-1")
            break
        except requests.RequestException as exc:
            if attempt == RETRIES - 1:
                log.warning("NOHRSC %s: %s", day, exc)
                break
            time.sleep(min(5 * 2**attempt, 60))
    time.sleep(PAUSE_S)
    df = parse(text) if text else pd.DataFrame(columns=COLS)
    if text and day <= date.today() - timedelta(days=CACHE_AFTER_DAYS):
        cache.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(cache, "wt", newline="") as f:
            df.to_csv(f, index=False)
    return df


def fetch_reports(begin: date, end: date, ids: set[str] | None = None) -> pd.DataFrame:
    """Every 24 h report received from `begin` 00 UTC to `end` 00 UTC + 1 day
    (only those of `ids` when given: each file is filtered as it is read, so a
    long history stays small)."""
    frames = []
    for i in range((end - begin).days + 2):
        f = fetch_file(begin + timedelta(days=i))
        f = f[f["duration_h"] == 24]
        if ids is not None:
            f = f[f["id"].isin(ids)]
        if len(f):
            frames.append(f)
    if not frames:
        return pd.DataFrame(columns=COLS)
    return pd.concat(frames, ignore_index=True).drop_duplicates(["id", "time_utc", "duration_h"])


def assign_day(end_utc: datetime, zone) -> tuple[date, float]:
    """Local day a 24 h window ending at end_utc mostly covers, and how many
    of its hours fall in that day."""
    local = end_utc.astimezone(zone)
    e = local.hour + local.minute / 60
    if e >= 12:
        return local.date(), e
    return local.date() - timedelta(days=1), 24 - e


def daily(station_ids: list[str], begin: date, end: date, zones: dict[str, object] | None = None) -> pd.DataFrame:
    """Truth frame for local days [begin, end]. zones: station_id -> tzinfo
    (default: a solar offset from the report's longitude)."""
    zones = zones or {}
    by_id = {nohrsc_id(s): s for s in station_ids}
    raw = fetch_reports(begin, end + timedelta(days=1), set(by_id))
    raw = raw[(raw["duration_h"] == 24) & raw["id"].isin(by_id)]
    got: dict[tuple[str, date], list[tuple[float, float]]] = {}
    off: set[tuple[str, date]] = set()
    for r in raw.itertuples():
        sid = by_id[r.id]
        zone = zones.get(sid)
        if zone is None:
            if pd.isna(r.lon):
                continue
            zone = timezone(timedelta(hours=round(r.lon / 15)))
        t = datetime.fromisoformat(r.time_utc).replace(tzinfo=timezone.utc)
        d, hours = assign_day(t, zone)
        if hours < MIN_OVERLAP_H:
            off.add((sid, d))
            continue
        got.setdefault((sid, d), []).append((hours, float(r.amount_in)))
    rows = []
    for sid in station_ids:
        for i in range((end - begin).days + 1):
            d = begin + timedelta(days=i)
            reps = got.get((sid, d))
            snow, flag = float("nan"), truth.QC_OK
            if not reps:
                flag = QC_OFF_HOUR if (sid, d) in off else truth.QC_MISSING
            else:
                vals = {round(v, 1) for _, v in reps}
                if len(vals) > 1:
                    flag = QC_CONFLICT
                else:
                    v = reps[0][1]
                    if v < 0 or v > truth.MAX_PLAUSIBLE_SNOW24_IN:
                        flag = truth.QC_IMPLAUSIBLE
                    else:
                        snow = v
            rows.append({"station_id": sid, "date": d, "snow24": snow,
                         "valid": flag == truth.QC_OK, "qc_flag": flag})
    return pd.DataFrame(rows, columns=["station_id", "date", "snow24", "valid", "qc_flag"])
