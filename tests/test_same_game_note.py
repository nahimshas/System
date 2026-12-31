"""Same-game note counts by GAME, not team (Dec 31 2026: 4 Ravens + 1 Bengals
prop in one game read "4 of" on the Ravens and nothing on the Bengal)."""
from src.models.prop_hit_rate import same_game_notes


def _p(team, opp):
    return {"team": team, "opponent": opp, "note": ""}


def test_both_teams_of_one_game_share_the_count():
    picks = [_p("Baltimore Ravens", "Cincinnati Bengals") for _ in range(4)]
    picks.append(_p("Cincinnati Bengals", "Baltimore Ravens"))
    same_game_notes(picks, "NFL")
    assert all(p["note"].startswith("5 of today's 5 NFL props") for p in picks)


def test_under_three_clears_a_stale_note():
    picks = [_p("A", "B"), _p("B", "A"), _p("C", "D")]
    picks[0]["note"] = "4 of today's 5 NFL props are from this game"
    same_game_notes(picks, "NFL")
    assert all(p["note"] == "" for p in picks)
