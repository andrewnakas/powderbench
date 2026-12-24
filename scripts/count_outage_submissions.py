"""Add the outage submissions to rounds that already resolved, against each round's committed truth.
Every entry already in a result file stays exactly as it is. python scripts/count_outage_submissions.py"""

import csv
import json
from datetime import date, timedelta

import pandas as pd

from powderbench import climatology, rounds
from powderbench.leagues import get_league
from powderbench.stations import by_id, data_dir


def main() -> None:
    with (data_dir() / rounds.OUTAGE_FILE).open(newline="") as f:
        listed = list(csv.DictReader(f))
    for name, day in sorted({(r["league"], r["round"]) for r in listed}):
        league, d = get_league(name), date.fromisoformat(day)
        out = rounds.results_dir(league) / f"{day}.json"
        if not out.exists():
            print(f"{name}/{day}: still open, the daily run scores it")
            continue
        payload = json.loads(out.read_text())
        ids = rounds.round_station_ids(league, d)
        registry = by_id(name)
        stations = [registry[s] for s in ids if s in registry]
        truth_d = pd.read_csv(rounds.round_dir(league, d) / "truth.csv")
        climo = climatology.climatology_prediction(d, league)
        deadline = league.cutoff_utc(d) + timedelta(minutes=rounds.GRACE_MINUTES)
        for r in listed:
            if (r["league"], r["round"]) != (name, day) or r["team"] in payload["teams"]:
                continue
            path = rounds.submissions_dir(league, d) / f"{r['team']}.csv"
            m = rounds.score_submission(league, d, path, truth_d, climo, stations, ids, deadline)
            payload["teams"][r["team"]] = m
            print(f"{name}/{day} {r['team']}: {m.get('powder_score')} late={m.get('late')}")
        payload["teams"] = dict(sorted(payload["teams"].items()))
        out.write_text(json.dumps(payload, indent=1))


if __name__ == "__main__":
    main()
