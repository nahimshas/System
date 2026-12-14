"""Back-to-back wording must be oriented to the picked team (Dec 14 2026:
the Celtics ML card said Boston's own back-to-back gave Boston a fatigue edge)."""
from src.report.card_context import _nba_narrative, _nhl_narrative, _b2b_sentence

SIG_PICK_TIRED = [
    "Home court advantage: Boston Celtics (+2%)",
    "Boston Celtics on back-to-back (-2%)",
    "Model projected score: Boston Celtics 114 — Washington Wizards 99",
]


def test_pick_on_b2b_is_not_called_an_advantage():
    txt = _nba_narrative("Boston Celtics", "Moneyline", SIG_PICK_TIRED, [], 0.05)
    assert "fatigue advantage" not in txt
    assert "despite" in txt


def test_spread_pick_on_b2b():
    txt = _nba_narrative("Boston Celtics -12.5", "Spread", SIG_PICK_TIRED, [], 0.05)
    assert "fatigue advantage" not in txt


def test_opponent_on_b2b_is_an_advantage():
    sig = ["Washington Wizards on back-to-back — favors Boston Celtics (+2%)"]
    txt = _nba_narrative("Boston Celtics", "Moneyline", sig, [], 0.05)
    assert "Washington Wizards is on zero rest" in txt
    assert "giving Boston Celtics" in txt


def test_both_on_b2b_cancels():
    sig = ["Boston Celtics on back-to-back (-2%)",
           "Washington Wizards on back-to-back — favors Boston Celtics (+2%)"]
    assert "cancels out" in _nba_narrative("Boston Celtics", "Moneyline", sig, [], 0.05)
    assert "cancels out" in _nhl_narrative("Boston Bruins", "Moneyline",
        ["Boston Bruins on back-to-back (-2%)",
         "Ottawa Senators on back-to-back — favors Boston Bruins (+2%)"], [], 0.05)


def test_nhl_pick_on_b2b():
    txt = _nhl_narrative("Boston Bruins", "Moneyline",
                         ["Boston Bruins on back-to-back (-2%)"], [], 0.05)
    assert "situational edge for" not in txt and "advantage" not in txt


def test_empty():
    assert _b2b_sentence("X", [], "small") == ""
