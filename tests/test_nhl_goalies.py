"""Starting goalies in the NHL model (Dec 6 2026, checkpoint nhl_starting_goalies)."""
import copy
from datetime import date

import pytest

from src.data import nhl_goalies as ng


def _row(name, pid, sa, sv, gs=10):
    return {"goalieFullName": name, "playerId": pid, "shotsAgainst": sa,
            "saves": sv, "gamesStarted": gs}


@pytest.fixture(autouse=True)
def _clear():
    ng._summary_cache.clear()
    yield
    ng._summary_cache.clear()


def test_season_ids():
    assert ng._season_ids(date(2026, 12, 6)) == ("20262027", "20252026")
    assert ng._season_ids(date(2027, 3, 1)) == ("20262027", "20252026")


def test_quality_sign_and_shrinkage(monkeypatch):
    cur = [_row("Good Goalie", 1, 1000, 920), _row("Bad Goalie", 2, 1000, 880),
           _row("Rookie", 3, 30, 30, gs=1)]
    monkeypatch.setattr(ng, "_summary", lambda sid: cur if sid == "20262027" else [])
    t = ng.quality_table(date(2026, 12, 6))
    assert t["Good Goalie"]["gsaa_pg"] > 0 > t["Bad Goalie"]["gsaa_pg"]
    # 30 perfect shots barely move a goalie off average (1200-shot shrink).
    assert 0 < t["Rookie"]["gsaa_pg"] < 0.1


def test_fails_open(monkeypatch):
    monkeypatch.setattr(ng, "_summary", lambda sid: [])
    assert ng.quality_table(date(2026, 12, 6)) == {}
    import src.data.game_types as gt
    monkeypatch.setattr(gt, "_fetch_events", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert ng.slate_goalies("2026-12-06") == {}


def test_slate_reads_espn_probables(monkeypatch):
    monkeypatch.setattr(ng, "_summary", lambda sid: [_row("Joel Hofer", 1, 500, 470)]
                        if sid == "20262027" else [])
    ev = {"competitions": [{"competitors": [
        {"team": {"displayName": "St. Louis Blues"}, "probables": [
            {"name": "probableStartingGoalie", "athlete": {"fullName": "Joel Hofer"},
             "status": {"name": "Expected"}}]},
        {"team": {"displayName": "Nashville Predators"}, "probables": []},
    ]}]}
    import src.data.game_types as gt
    monkeypatch.setattr(gt, "_fetch_events", lambda *a: [ev])
    out = ng.slate_goalies("2026-12-06")
    assert out["St. Louis Blues"]["name"] == "Joel Hofer"
    assert out["St. Louis Blues"]["status"] == "Expected"
    assert out["St. Louis Blues"]["gsaa_pg"] is not None
    assert "Nashville Predators" not in out


def _ctx(goalies):
    stats = {"net_rtg": 0.2, "gpg": 3.1, "gapg": 2.9, "wins": 10, "losses": 8, "ot_losses": 2}
    return {"season_stats": {"St. Louis Blues": dict(stats), "Nashville Predators": dict(stats)},
            "recent_form": {}, "rest_days": {}, "injuries": {}, "goalies": goalies}


def _home_raw(ctx):
    from src.models.edge_finder import analyze_nhl_game
    g = {"home_team": "St. Louis Blues", "away_team": "Nashville Predators",
         "commence_time": "2026-12-06T22:00Z", "id": "t",
         "moneyline": {"home_prob": 0.52, "away_prob": 0.48}}
    analyze_nhl_game(g, ctx, {}, min_edge=0.0)
    c = [x for x in g["_decision"]["candidates"] if x.get("side") == "St. Louis Blues"][0]
    return c["model_prob_raw"], g["_decision"]["features"]


def test_better_home_goalie_raises_home_prob():
    base, f0 = _home_raw(_ctx({}))
    up, f1 = _home_raw(_ctx({"St. Louis Blues": {"name": "A", "status": "Confirmed", "gsaa_pg": 0.3},
                             "Nashville Predators": {"name": "B", "status": "Expected", "gsaa_pg": 0.0}}))
    down, _ = _home_raw(_ctx({"St. Louis Blues": {"name": "A", "status": "Confirmed", "gsaa_pg": -0.3}}))
    assert down < base < up
    assert f0["goalie_margin"] == 0.0
    assert f1["home_goalie"] == "A" and f1["away_goalie_status"] == "Expected"
    assert f1["goalie_margin"] == pytest.approx(0.3)


def test_unrated_goalie_counts_as_average():
    base, _ = _home_raw(_ctx({}))
    same, _ = _home_raw(_ctx({"St. Louis Blues": {"name": "A", "status": "Expected", "gsaa_pg": None}}))
    assert same == pytest.approx(base)
