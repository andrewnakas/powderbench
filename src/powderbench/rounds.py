"""Live round lifecycle, per league.

A round is named by its target-start date D. The league config sets when
submissions lock (stations: 00:00 UTC on D; era5/resorts: 11:00 UTC on D-1, ahead
of every station's local day-D start) and when the round matures for scoring
(stations: D+3 15:00 UTC once SNOTEL posts end-of-day D+2; era5: D+8,
after ERA5's ~5-day archive lag).

Anti-cheat: a submission only counts as on-time if its file first landed on
the main branch (merge commit time, which GitHub sets and authors can't forge)
before the cutoff. Late files are still scored but flagged and excluded from
official leaderboard aggregation. The rule applies to baselines and house
agents too (they're generated 2.5-9 h before the cutoff).

One exception: auto-merge was down from 2026-12-02 to 2026-12-23, a fault on the
benchmark's side. Files listed in data/outage_2026-12.csv count by the time
GitHub received them in their pull request instead (see docs/RULES.md).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from . import HORIZONS, baselines, climatology, scoring, truth
from .leagues import League, get_league, load_leagues
from .stations import by_id, data_dir, station_ids
from .truth_sources import daily_truth
from .validate import validate_submission

log = logging.getLogger(__name__)

GRACE_MINUTES = 5


def round_dir(league: League, d: date) -> Path:
    return data_dir() / "rounds" / league.name / d.isoformat()


def submissions_dir(league: League, d: date) -> Path:
    return data_dir() / "submissions" / league.name / d.isoformat()


def results_dir(league: League) -> Path:
    return data_dir() / "results" / league.name / "rounds"


def open_round(league: League, d: date) -> Path:
    rdir = round_dir(league, d)
    rdir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "round_id": d.isoformat(),
        "league": league.name,
        "truth_source": league.truth_source,
        "cutoff_utc": league.cutoff_utc(d).isoformat(),
        "target_days": [(d + timedelta(days=i)).isoformat() for i in range(3)],
        "horizons_h": list(HORIZONS),
        "stations": station_ids(league.name),
        "featured": station_ids(league.name, featured_only=True),
        "status": "open",
        "opened_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path = rdir / "round.json"
    path.write_text(json.dumps(manifest, indent=1))
    sdir = submissions_dir(league, d)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / ".gitkeep").touch()
    return path


# a scheduled open runs in the cutoff hour and opens the round ~24 h ahead
OPEN_AHEAD_H = 24


def missing_rounds(league: League, now: datetime | None = None) -> list[date]:
    """Rounds that should be open by now but never were: in season, cutoff
    still ahead and at most OPEN_AHEAD_H away, no round.json. GitHub drops
    scheduled runs and the shared queue cancels pending ones, so any later run
    can open them while there is still time to submit."""
    now = now or datetime.now(timezone.utc)
    out = []
    for k in range(-1, league.cutoff_days_before + 3):
        d = now.date() + timedelta(days=k)
        left_h = (league.cutoff_utc(d) - now).total_seconds() / 3600
        if not league.in_season(d) or not 0 < left_h <= OPEN_AHEAD_H:
            continue
        if not (round_dir(league, d) / "round.json").exists():
            out.append(d)
    return out


def submit_baselines(league: League, d: date, mode: str = "live") -> dict[str, Path]:
    """Write baseline submissions for round d (run shortly before the cutoff).
    mode="hindcast" pulls archived forecasts instead — used for dry runs."""
    out = {}
    sdir = submissions_dir(league, d)
    sdir.mkdir(parents=True, exist_ok=True)
    # predict exactly the round's frozen station set (the registry may have
    # grown since the round opened; extra rows would fail validation)
    allowed = set(round_station_ids(league, d))
    for team, pred in baselines.all_baselines(league, d, mode=mode).items():
        if len(pred):
            pred = pred[pred["station_id"].isin(allowed)]
        path = sdir / f"{team}.csv"
        pred.to_csv(path, index=False)
        out[team] = path
    return out


def _biggest_24h(truth_d: pd.DataFrame, league: League) -> dict | None:
    """The deepest valid 24h total this round — the storm headline."""
    h24 = truth_d[(truth_d["horizon_h"] == 24) & truth_d["valid"]]
    if not len(h24) or h24["truth_in"].max() <= 0:
        return None
    top = h24.loc[h24["truth_in"].idxmax()]
    station = by_id(league.name).get(top["station_id"])
    return {
        "station_id": top["station_id"],
        "resort": station.resort if station else top["station_id"],
        "inches": round(float(top["truth_in"]), 1),
    }


def counted_version(path: Path, deadline: datetime) -> tuple[str | None, bool]:
    """The version of a submission that is scored, and whether it is late.

    A team may update its file any time before the cutoff (docs/RULES.md), so
    the newest version that landed on the branch by the deadline counts and a
    later update is ignored; scoring the file as it stands would let an update
    merged after the cutoff count as on time, since the file itself first
    landed before it. Returns (that version's text, False). When no version
    landed by the deadline: (None, True), and the file is scored as it stands,
    flagged late, as before. Outside git there is no landing time: late too."""
    try:
        log_out = subprocess.run(
            ["git", "log", "--format=%H %cI", "--", path.name],
            capture_output=True, text=True, cwd=path.parent, check=True,
        ).stdout.split("\n")
    except Exception:
        return None, True
    for line in log_out:  # newest first
        if not line.strip():
            continue
        sha, when = line.split()
        if datetime.fromisoformat(when) > deadline:
            continue
        try:
            text = subprocess.run(
                ["git", "show", f"{sha}:./{path.name}"],
                capture_output=True, text=True, cwd=path.parent, check=True,
            ).stdout
        except Exception:  # deleted by that commit: nothing counted then
            return None, True
        return text, False
    return None, True


OUTAGE_FILE = "outage_2026-12.csv"


def outage_receipt(league: League, d: date, path: Path, deadline: datetime) -> dict | None:
    """The outage list's row for this submission, if GitHub received exactly
    this file by the deadline. The hash ties the row to that version: a file
    changed since then is late, as usual."""
    listed = data_dir() / OUTAGE_FILE
    if not listed.exists():
        return None
    with listed.open(newline="") as f:
        for row in csv.DictReader(f):
            if (row["league"], row["round"], row["team"]) != (league.name, d.isoformat(), path.stem):
                continue
            if datetime.fromisoformat(row["received_utc"]) > deadline:
                return None
            return row if hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"] else None
    return None


def score_submission(league: League, d: date, sub_path: Path, truth_d: pd.DataFrame, climo_pred: pd.DataFrame,
                     stations: list, ids: list[str], deadline: datetime | None) -> dict:
    """One team's entry in the round result. deadline None: not enforced."""
    text, late, receipt = None, False, None
    if deadline is not None:  # everyone, baselines and house agents included
        text, late = counted_version(sub_path, deadline)
        if late:
            receipt = outage_receipt(league, d, sub_path, deadline)
            late = receipt is None

    def source():
        return io.StringIO(text) if text is not None else sub_path

    res = validate_submission(source(), league=league, round_stations=ids)
    if not res.ok:
        return {"invalid": True, "errors": res.errors}
    metrics = scoring.score_tracks(pd.read_csv(source()), truth_d, climo_pred, stations)
    metrics["late"] = late
    if receipt:
        metrics["outage_pr"] = int(receipt["pr"])
    return metrics


def round_station_ids(league: League, d: date) -> list[str]:
    """The round's station set: the manifest snapshot taken at open time
    (falls back to the live registry for rounds opened before snapshots)."""
    manifest = round_dir(league, d) / "round.json"
    if manifest.exists():
        snap = json.loads(manifest.read_text()).get("stations")
        if snap:
            return list(snap)
    return station_ids(league.name)


def resolve_round(league: League, d: date, enforce_deadline: bool = True) -> dict | None:
    """Score all submissions for round d against QC'd truth. Returns the round
    result payload, or None if the round hasn't matured."""
    if not league.matured(d):
        return None
    rdir = round_dir(league, d)
    ids = round_station_ids(league, d)
    registry = by_id(league.name)
    stations = [registry[sid] for sid in ids if sid in registry]
    daily = daily_truth(league, ids, d - timedelta(days=1), d + timedelta(days=2))
    truth_d = truth.window_truth(daily, d)

    rdir.mkdir(parents=True, exist_ok=True)
    truth_d.to_csv(rdir / "truth.csv", index=False)

    climo_pred = climatology.climatology_prediction(d, league)
    deadline = league.cutoff_utc(d) + timedelta(minutes=GRACE_MINUTES)
    teams: dict[str, dict] = {}
    for sub_path in sorted(submissions_dir(league, d).glob("*.csv")):
        teams[sub_path.stem] = score_submission(
            league, d, sub_path, truth_d, climo_pred, stations, ids, deadline if enforce_deadline else None)

    obs_ref = None
    try:
        from .obsfeeds import collect_observations

        obs = collect_observations(league.name, d, d + timedelta(days=2))
        if len(obs):
            obs_ref = obs.groupby(["station_id", "feed"])["snow24_obs_in"].sum().reset_index().to_dict("records")
    except Exception:
        log.warning("observation feeds failed for %s/%s", league.name, d, exc_info=True)

    payload = {
        "round_id": d.isoformat(),
        "league": league.name,
        "resolved_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "observations_72h": obs_ref,
        "qc": {
            "station_horizons_valid": int(truth_d["valid"].sum()),
            "station_horizons_voided": int((~truth_d["valid"]).sum()),
        },
        "biggest_24h": _biggest_24h(truth_d, league),
        "teams": teams,
    }
    rdir_results = results_dir(league)
    rdir_results.mkdir(parents=True, exist_ok=True)
    (rdir_results / f"{d.isoformat()}.json").write_text(json.dumps(payload, indent=1))

    manifest_path = rdir / "round.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        manifest["status"] = "resolved"
        manifest_path.write_text(json.dumps(manifest, indent=1))
    return payload


def resolve_matured(league: League | None = None, failures: list[str] | None = None) -> list[str]:
    """Resolve every open round that has matured (all leagues by default).
    Returns resolved round ids as '<league>/<date>'.

    A round whose truth or scoring fails is logged, appended to `failures`
    ('<league>/<date>: <error>') and left open for the next run; the other
    rounds still resolve. Before this, one source outage (Frost 503 on
    2026-12-01) stopped the run and lost every round it had already scored."""
    resolved = []
    for lg in [league] if league else load_leagues():
        rounds_root = data_dir() / "rounds" / lg.name
        if not rounds_root.exists():
            continue
        for rdir in sorted(rounds_root.iterdir()):
            manifest_path = rdir / "round.json"
            if not manifest_path.exists():
                continue
            manifest = json.loads(manifest_path.read_text())
            if manifest.get("status") == "resolved":
                continue
            d = date.fromisoformat(manifest["round_id"])
            rid = f"{lg.name}/{manifest['round_id']}"
            try:
                ok = resolve_round(lg, d)
            except Exception as exc:  # noqa: BLE001 - one source outage must not stop the others
                log.exception("resolving %s failed; left open for the next run", rid)
                if failures is not None:
                    failures.append(f"{rid}: {type(exc).__name__}: {exc}")
                continue
            if ok:
                resolved.append(rid)
    return resolved
