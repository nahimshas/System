"""Dec 3 2026: the debrief's per-prop 'what happened' note (deterministic)."""
from src.report.prop_story import story


def _summary(stats_keys, stats, *, team_score=110, opp_score=104, period=4,
             dnp=False, reason="", injuries=None, name="Test Player"):
    return {
        "header": {"competitions": [{"status": {"period": period}, "competitors": [
            {"id": "1", "score": str(team_score)}, {"id": "2", "score": str(opp_score)}]}]},
        "boxscore": {"players": [{"team": {"id": "1"}, "statistics": [{
            "keys": stats_keys, "athletes": [{
                "athlete": {"displayName": name}, "stats": [] if dnp else stats,
                "didNotPlay": dnp, "reason": reason}]}]}]},
        "injuries": injuries or [],
    }


NBA_KEYS = ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted",
            "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "fouls"]


def test_blowout_benching():
    s = _summary(NBA_KEYS, ["22", "8", "3-9", "1-4", "2"], team_score=135, opp_score=105)
    t = story("NBA", {"player": "Test Player", "prop_type": "Points Over", "side": "Yes",
                      "market_line": 10}, "LOST", 8, {"minutes_season": 34}, s)
    assert "Played only 22 min (usually 34)" in t and "30-point blowout" in t


def test_foul_trouble_and_unexplained_minutes():
    s = _summary(NBA_KEYS, ["18", "6", "2-5", "0-1", "5"])
    t = story("NBA", {"player": "Test Player", "prop_type": "Points Over", "side": "Yes",
                      "market_line": 10}, "LOST", 6, {"minutes_season": 32}, s)
    assert "Foul trouble (5 fouls)" in t
    s = _summary(NBA_KEYS, ["15", "6", "2-5", "0-1", "1"])
    t = story("NBA", {"player": "Test Player", "prop_type": "Points Over", "side": "Yes",
                      "market_line": 10}, "LOST", 6, {"minutes_season": 32}, s)
    assert "check the news" in t


def test_cold_shooting_and_margin():
    s = _summary(NBA_KEYS, ["34", "9", "3-14", "1-6", "2"])
    t = story("NBA", {"player": "Test Player", "prop_type": "Points Over", "side": "Yes",
                      "market_line": 10}, "LOST", 9, {"minutes_season": 33}, s)
    assert "Cold shooting night: 3-of-14" in t and "Missed by one." in t


def test_dnp_uses_injury_report_and_never_says_loss():
    inj = [{"injuries": [{"athlete": {"displayName": "Test Player"}, "status": "Out",
                          "details": {"type": "Knee"}}]}]
    t = story("NBA", {"player": "Test Player", "prop_type": "Rebounds Over", "side": "Yes",
                      "market_line": 10}, "DNP", None, {}, _summary(NBA_KEYS, [], dnp=True, injuries=inj))
    assert t.startswith("Did not play — listed out (knee)") and "not a loss" in t


def test_nhl_points_breakdown_and_no_side_wording():
    keys = ["timeOnIce", "powerPlayTimeOnIce", "goals", "assists", "shotsTotal"]
    s = _summary(keys, ["18:10", "3:05", "2", "1", "4"])
    t = story("NHL", {"player": "Test Player", "prop_type": "Points Over", "side": "No",
                      "market_line": 2}, "LOST", 3, {"minutes_season": 17.5}, s)
    assert "2 goals, 1 assist, 4 shots on goal, 3 min on the power play." in t
    assert "the bet needed 1 or fewer" in t


def test_nfl_receiving_volume():
    keys = ["receptions", "receivingYards", "receivingTargets"]
    t = story("NFL", {"player": "Test Player", "prop_type": "Receptions Over", "side": "No",
                      "market_line": 4}, "WON", 2, {}, _summary(keys, ["2", "19", "5"], team_score=21, opp_score=24))
    assert "2 catches on 5 targets for 19 yards." in t


def test_missing_player_gives_no_invented_story_when_pending():
    assert story("NBA", {"player": "Nobody", "prop_type": "Points Over", "side": "Yes",
                         "market_line": 10}, "PENDING", None, {}, _summary(NBA_KEYS, ["30", "20", "8-15", "2-5", "1"])) == ""
