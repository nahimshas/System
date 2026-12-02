"""Bankroll reset (user's decision, Dec 2 2026).

The morning reconcile recomputes the bankroll from history.json, so the reset
has to live in the FORMULA, not in state/bankroll.json — a $100 written there
alone would be reconciled back to the $10 floor the next morning.
"""
from src.config import BANKROLL_RESET_DATE, BANKROLL_RESET_AMOUNT
from src.state.bankroll import ledger_bankroll


def _rec(date, pnl, result="WON"):
    return {"date": date, "result": result, "actual_pnl": pnl}


def test_pre_reset_losses_do_not_count():
    hist = [_rec("2026-11-01", -122.13, "LOST"), _rec("2026-12-01", 0.46)]
    assert ledger_bankroll(hist)[0] == BANKROLL_RESET_AMOUNT == 100.0


def test_results_on_and_after_the_reset_date_count():
    hist = [_rec("2026-11-30", -50, "LOST"),
            _rec(BANKROLL_RESET_DATE, 3.25),
            _rec("2026-12-05", -1.0, "LOST"),
            _rec("2026-12-06", 9.0, "PENDING")]
    bank, pnl = ledger_bankroll(hist)
    assert pnl == 2.25 and bank == 102.25


def test_floor_still_applies():
    assert ledger_bankroll([_rec("2026-12-10", -500, "LOST")])[0] == 10.0


def test_health_check_uses_the_same_formula():
    import inspect
    from tools.analysis import health_report
    src = inspect.getsource(health_report.check_bankroll)
    assert "ledger_bankroll" in src and "100.0 + pnl" not in src
