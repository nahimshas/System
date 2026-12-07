"""Starter / bench label on prop cards (user, Dec 7 2026). Display only."""
from types import SimpleNamespace

from src.data import player_roles


def _box(aid, starter):
    return {"boxscore": {"players": [{"statistics": [{"athletes": [
        {"athlete": {"id": "1"}, "starter": True},
        {"athlete": {"id": str(aid)}, "starter": starter}]}]}]}}


def test_nba_box_flag():
    assert player_roles.started_in_box(_box(7, True), "7") is True
    assert player_roles.started_in_box(_box(7, False), "7") is False
    assert player_roles.started_in_box(_box(7, None), "7") is None
    assert player_roles.started_in_box({}, "7") is None


def test_nba_uses_most_recent_game(monkeypatch):
    seen = []
    def fake(path, ev):
        seen.append(ev)
        return _box(9, False)
    monkeypatch.setattr(player_roles, "_summary", fake)
    log = SimpleNamespace(games=[{"event_id": "new"}, {"event_id": "old"}])
    assert player_roles.role("NBA", "9", log) == "Bench"
    assert seen == ["new"]


def test_nfl_depth_chart_offense_only():
    chart = {"depthchart": [
        {"positions": {"lde": {"athletes": [{"id": "50"}]}}},
        {"positions": {"qb": {"athletes": [{"id": "4"}, {"id": "5"}]},
                       "wr3": {"athletes": [{"id": "19"}]},
                       "rb": {"athletes": [{"id": "33"}, {"id": "19"}]}}}]}
    r = player_roles.depth_ranks(chart)
    assert r == {"4": 0, "5": 1, "19": 0, "33": 0}


def test_nhl_and_failures_give_no_label(monkeypatch):
    assert player_roles.role("NHL", "1", SimpleNamespace(games=[{"event_id": "x"}])) is None
    assert player_roles.role("NBA", None) is None
    monkeypatch.setattr(player_roles, "_summary", lambda *a: 1 / 0)
    assert player_roles.role("NBA", "9", SimpleNamespace(games=[{"event_id": "x"}])) is None


def test_card_and_dict_carry_it():
    src = open("src/report/templates/report_spa.html").read()
    assert '<span class="prop-role">{{ prop.role }}</span>' in src
    assert '"role":' in open("src/state/manager.py").read()
