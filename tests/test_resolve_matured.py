"""resolve_matured keeps going when one round fails (2026-12-01: a Frost 503 on a
nordic round stopped the whole scoring run and lost the rounds it had scored)."""
import json
from datetime import date

import requests

from powderbench import rounds
from powderbench.leagues import get_league


def _open_round(root, league, rid):
    rdir = root / "rounds" / league / rid
    rdir.mkdir(parents=True)
    (rdir / "round.json").write_text(json.dumps({"round_id": rid, "status": "open"}))


def test_one_failing_round_does_not_stop_the_others(tmp_path, monkeypatch):
    lg = get_league("stations")  # leagues.yaml lives in the real data dir
    monkeypatch.setenv("POWDERBENCH_DATA_DIR", str(tmp_path))
    for rid in ("2026-11-27", "2026-11-28", "2026-11-29"):
        _open_round(tmp_path, "stations", rid)

    def fake_resolve(lg, d):
        if d == date(2026, 11, 28):
            raise requests.HTTPError("503")
        return {"round_id": d.isoformat()}

    monkeypatch.setattr(rounds, "resolve_round", fake_resolve)
    failures = []
    done = rounds.resolve_matured(lg, failures=failures)

    assert done == ["stations/2026-11-27", "stations/2026-11-29"]
    assert len(failures) == 1 and failures[0].startswith("stations/2026-11-28: HTTPError")


def test_failures_list_is_optional(tmp_path, monkeypatch):
    lg = get_league("stations")
    monkeypatch.setenv("POWDERBENCH_DATA_DIR", str(tmp_path))
    _open_round(tmp_path, "stations", "2026-11-28")
    monkeypatch.setattr(rounds, "resolve_round", lambda lg, d: (_ for _ in ()).throw(RuntimeError("boom")))
    assert rounds.resolve_matured(lg) == []
