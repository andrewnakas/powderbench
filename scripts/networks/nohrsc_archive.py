"""The NOHRSC archive behind scripts/networks/nohrsc.py's station record.

    python scripts/networks/nohrsc_archive.py harvest RAW 2005-12-01 2026-11-28
        one csv.gz per month of every snowfall report (the 00 UTC file of each
        day covers the 24 h before it; 1 request/s, about 2 h for the archive;
        months already saved are skipped, except the last two)
    python scripts/networks/nohrsc_archive.py record RAW stats.csv
        per station: name, position, last report, seasons with >= 54 Dec-Feb
        days reported, mean Oct-May snowfall (scaled by the share of days
        reported), first and last solid season. Days here are approximate
        (window end minus 12 h in solar time); the league's own day rule is
        applied by the climatology pass in nohrsc.py.

Run it where there are a few GB free: the record step streams month by month.
Run one harvest at a time: two writing the same month corrupt it.
"""

from __future__ import annotations

import csv
import glob
import gzip
import io
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

URL = "https://www.nohrsc.noaa.gov/nsa/discussions_text/National/snowfall/{ym}/snowfall_{ymd}00_e.txt"
UA = {"User-Agent": "PowderBench/0.1 (+https://powderbench.com)"}
COLS = ["id", "name", "lat", "lon", "elev_ft", "element", "time_utc", "amount_in", "duration_h", "zip"]


def _get(d: date) -> str | None:
    url = URL.format(ym=d.strftime("%Y%m"), ymd=d.strftime("%Y%m%d"))
    for k in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return r.read().decode("latin-1")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:  # noqa: BLE001 - network: retry
            pass
        time.sleep(15 * (k + 1))
    print("FAILED", d, flush=True)
    return None


def _rows(text: str) -> set[tuple]:
    """Snowfall rows of one file, columns read by header name (files before
    ~2007 have no coordinates and hour-only times)."""
    out, hdr = set(), None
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
        out.add((r[0], g("Name"), g("Latitude"), g("Longitude"), g("Elevation").replace(" feet", ""),
                 "snowfall", tm, g("Amount"), g("Duration"), g("Zip_Code")))
    return out


def harvest(raw: Path, start: date, end: date) -> None:
    raw.mkdir(parents=True, exist_ok=True)
    d = start
    while d <= end:
        m0 = d.replace(day=1)
        nxt = (m0 + timedelta(days=32)).replace(day=1)
        path = raw / f"{m0:%Y-%m}.csv.gz"
        if path.exists() and nxt <= date.today() - timedelta(days=40):
            d = nxt
            continue
        rows: set[tuple] = set()
        while d < nxt and d <= end:
            text = _get(d)
            time.sleep(1.0)
            if text:
                rows |= _rows(text)
            d += timedelta(days=1)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", newline="") as f:
            w = csv.writer(f)
            w.writerow(COLS)
            w.writerows(sorted(rows, key=lambda x: (x[6], x[0])))
        tmp.rename(path)
        print(f"{m0:%Y-%m} {len(rows)} reports", flush=True)


def record(raw: Path, out: Path) -> None:
    import pandas as pd

    parts, meta = [], {}
    for f in sorted(glob.glob(f"{raw}/*.csv.gz")):
        d = pd.read_csv(f, usecols=["id", "name", "lat", "lon", "elev_ft", "time_utc", "amount_in", "duration_h"],
                        dtype={"id": str, "name": str}, low_memory=False)
        d = d[d["duration_h"] == 24]
        d = d.assign(t=pd.to_datetime(d["time_utc"], errors="coerce")).dropna(subset=["t"])
        solar = pd.to_timedelta((d["lon"].fillna(-100) / 15).round(), unit="h")
        d = d.assign(day=(d["t"] + solar - pd.Timedelta(hours=12)).dt.normalize()).drop_duplicates(["id", "day"])
        d = d[d["day"].dt.month.isin([10, 11, 12, 1, 2, 3, 4, 5])]
        m = d["day"].dt.month
        d = d.assign(season=d["day"].dt.year + (m >= 10), djf=m.isin([12, 1, 2]))
        parts.append(d.groupby(["id", "season"]).agg(n=("amount_in", "size"), djf=("djf", "sum"),
                                                     tot=("amount_in", "sum")))
        for r in d.sort_values("t").groupby("id").tail(1).itertuples():
            meta[r.id] = (r.name, r.lat, r.lon, r.elev_ft, r.t)
        print(f, len(d), flush=True)
    s = pd.concat(parts).groupby(level=[0, 1]).sum().reset_index()
    s["season_in"] = s["tot"] * 243 / s["n"].clip(lower=1)
    sol = s[s["djf"] >= 54]
    agg = sol.groupby("id").agg(seasons=("season", "size"), mean_season_in=("season_in", "mean"),
                               first_solid=("season", "min"), last_solid=("season", "max"))
    res = pd.DataFrame.from_dict(meta, orient="index", columns=["name", "lat", "lon", "elev_ft", "last_report"])
    res = res.join(agg, how="left")
    res.index.name = "id"
    res.to_csv(out)
    print(len(res), "ids;", int((res["seasons"] >= 3).sum()), "with 3+ solid seasons")


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "harvest":
        harvest(Path(sys.argv[2]), date.fromisoformat(sys.argv[3]), date.fromisoformat(sys.argv[4]))
    elif cmd == "record":
        record(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        raise SystemExit(__doc__)
