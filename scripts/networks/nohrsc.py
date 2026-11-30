"""Generate data/stations/nohrsc.csv: every snow-country NOHRSC snowfall
reporter (CoCoRaHS + NWS cooperative observers, reported same-day to NOAA
NOHRSC), for the `nohrsc` league.

Input: a per-station record built from the NOHRSC archive (24 h reports since
2005-12; the harvest and summary scripts are in scripts/networks/nohrsc_archive.py):
id, name, lat, lon, elev_ft, last_report, seasons (Oct-May seasons with >= 54
Dec-Feb days reported), mean_season_in, first_solid, last_solid.

Selection:
  - a stable station id (CoCoRaHS 'ST-CC-N', a 5-letter SHEF id, 'CAN-..');
    the archive's ad hoc 'lat_lon' labels are left out
  - reporting now: a report since ACTIVE_SINCE, and a solid recent season
    (last_solid >= RECENT_SEASON)
  - a record: >= MIN_SEASONS solid seasons
  - snow country: >= MIN_SEASON_IN of new snow in a mean Oct-May season
    (its own reports, scaled to the full season by the share of days reported)
State: the nearest GHCN-Daily station within MATCH_KM, else the CoCoRaHS id.
Featured: per state, the FEATURED_PER_STATE snowiest within NEAR_SKI_KM of a
ski area with 2+ lifts (the Open-Meteo baseline runs there only).

Climatology pass: once `powderbench build-climatology --league nohrsc` has
run, re-running this script keeps only stations whose climatology (built with
the league's own day rule, so observers who read the board near noon get
nothing) has an h24 mean on >= MIN_WINTER_DOYS of the ~90 Dec-Feb days and
>= MIN_SEASON_IN in a mean Oct-May season, and removes the dropped stations'
climatology rows.

    python scripts/networks/nohrsc.py --record /path/stats.csv --ghcnd-stations /path/ghcnd-stations.txt
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skiareas  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "stations" / "nohrsc.csv"
FIELDS = ["station_id", "slug", "name", "resort", "region", "state", "elevation_ft",
          "latitude", "longitude", "league", "tier", "network", "external_id"]
ACTIVE_SINCE = "2026-10-15"
RECENT_SEASON = 2025
MIN_SEASONS = 3
MIN_SEASON_IN = 30.0
MATCH_KM = 3.0
NEAR_SKI_KM = 15.0
FEATURED_PER_STATE = 5
CLIMO = ROOT / "data" / "climatology" / "nohrsc.csv.gz"
MIN_WINTER_DOYS = 60
COCORAHS = re.compile(r"(?:CAN-)?([A-Z]{2})-[A-Z]{2,3}-\d+")
SHEF = re.compile(r"[A-Z0-9]{3,4}[A-Z]\d|[A-Z]{3,5}")


def network(sid: str) -> str | None:
    if COCORAHS.fullmatch(sid):
        return "CoCoRaHS"
    if SHEF.fullmatch(sid):
        return "NWS"
    return None


def ghcnd_states(path: Path) -> list[tuple[float, float, str]]:
    out = []
    with path.open(encoding="latin-1") as f:
        for line in f:
            st = line[38:40].strip()
            if line[:2] in ("US", "CA") and st:
                out.append((float(line[12:20]), float(line[21:30]), st))
    return out


def nearest_state(lat: float, lon: float, grid: dict) -> str | None:
    best, dist = None, MATCH_KM
    for dl in (-1, 0, 1):
        for dn in (-1, 0, 1):
            for la, lo, st in grid.get((round(lat * 10) + dl, round(lon * 10) + dn), ()):
                d = skiareas.km(lat, lon, la, lo)
                if d < dist:
                    best, dist = st, d
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", type=Path, required=True)
    ap.add_argument("--ghcnd-stations", type=Path, required=True)
    a = ap.parse_args()
    grid: dict = {}
    for la, lo, st in ghcnd_states(a.ghcnd_stations):
        grid.setdefault((round(la * 10), round(lo * 10)), []).append((la, lo, st))
    rows, why = [], {}
    with a.record.open() as f:
        for r in csv.DictReader(f):
            sid, net = r["id"], network(r["id"])

            def drop(reason: str) -> None:
                why[reason] = why.get(reason, 0) + 1

            if net is None:
                drop("ad hoc id")
                continue
            if not r["lat"] or not r["seasons"]:
                drop("no solid season")
                continue
            if r["last_report"][:10] < ACTIVE_SINCE or float(r["last_solid"]) < RECENT_SEASON:
                drop("not reporting now")
                continue
            if float(r["seasons"]) < MIN_SEASONS:
                drop("short record")
                continue
            if float(r["mean_season_in"]) < MIN_SEASON_IN:
                drop("low snow")
                continue
            lat, lon = float(r["lat"]), float(r["lon"])
            name = re.sub(r",\s*[A-Z]{2}$", "", r["name"].strip()).title()
            m = COCORAHS.fullmatch(sid)
            state = nearest_state(lat, lon, grid) or (m.group(1) if m else "")
            if not state:
                drop("no state")
                continue
            area, ski_km = skiareas.nearest(lat, lon, min_lifts=2)
            rows.append({
                "station_id": f"{sid}:{state}:NOHRSC", "slug": f"nohrsc-{sid.lower()}",
                "name": name, "resort": skiareas.label(name, lat, lon),
                "region": state, "state": state, "elevation_ft": round(float(r["elev_ft"] or 0)),
                "latitude": round(lat, 4), "longitude": round(lon, 4), "league": "nohrsc",
                "tier": "network", "network": net, "external_id": sid,
                "_ski": ski_km, "_snow": float(r["mean_season_in"]),
            })
    if CLIMO.exists():
        import pandas as pd

        c = pd.read_csv(CLIMO, dtype={"station_id": str})
        h = c.dropna(subset=["h24_mean"])
        winter = h[(h["doy"] <= 59) | (h["doy"] >= 335)].groupby("station_id").size()
        season = h[(h["doy"] >= 274) | (h["doy"] <= 151)].groupby("station_id")["h24_mean"].sum()
        keep = []
        for row in rows:
            sid = row["station_id"]
            if winter.get(sid, 0) < MIN_WINTER_DOYS:
                drop("thin climatology")
            elif season.get(sid, 0.0) < MIN_SEASON_IN:
                drop("low snow (climatology)")
            else:
                row["_snow"] = float(season[sid])
                keep.append(row)
        rows = keep
        kept = {r["station_id"] for r in rows}
        if not c["station_id"].isin(kept).all():
            c[c["station_id"].isin(kept)].to_csv(CLIMO, index=False)
    by_state: dict = {}
    for row in rows:
        if row["_ski"] <= NEAR_SKI_KM:
            by_state.setdefault(row["state"], []).append(row)
    for group in by_state.values():
        for row in sorted(group, key=lambda x: -x["_snow"])[:FEATURED_PER_STATE]:
            row["tier"] = "featured"
    rows.sort(key=lambda x: x["station_id"])
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} stations ({sum(r['tier'] == 'featured' for r in rows)} featured) -> {OUT}")
    print("dropped:", why)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
