"""Parlays must size off the ROLLING bankroll (bug fixed Dec 1 2026).

For the system's whole history, build_parlays() called parlay_kelly() without a
budget, so every parlay was sized off the hardcoded $100 DAILY_BUDGET default
while singles compounded on the real bankroll. It stayed invisible because the
default happened to equal the starting bankroll — the error only appears once
the bankroll moves. These tests pin the two halves of the fix: the sizing
actually tracks the bankroll, and neither function offers a default that could
silently reintroduce a phantom notional.
"""
import inspect

from src.models.edge_finder import BetRecommendation
from src.models.kelly import parlay_kelly
from src.models.parlay_builder import build_parlays


def _rec(game, bet_type, pick, edge, model_prob, market_prob):
    fields = inspect.signature(BetRecommendation).parameters
    kw = {name: None for name in fields}
    kw.update(dict(game=game, bet_type=bet_type, pick=pick, edge=edge,
                   home_team="H", away_team="A"))
    for k, v in (("model_prob", model_prob), ("market_prob", market_prob),
                 ("confidence", "HIGH"), ("sport", "NBA"), ("signals", []),
                 ("contract_price", market_prob)):
        if k in fields:
            kw[k] = v
    return BetRecommendation(**{k: v for k, v in kw.items() if k in fields})


def _pool():
    # Two legs, different games, both comfortably above MIN_PARLAY_LEG_EDGE.
    return [
        _rec("A @ B", "Moneyline", "B", 0.09, 0.63, 0.54),
        _rec("C @ D", "Moneyline", "D", 0.08, 0.62, 0.54),
    ]


def _staked(bankroll):
    pars = build_parlays(_pool(), bankroll=bankroll)
    return round(sum(p.sizing.total_cost for p in pars), 2)


class TestParlayBankrollSizing:

    def test_no_default_budget_on_parlay_kelly(self):
        """A default budget is what made the bug silent — it must stay absent."""
        p = inspect.signature(parlay_kelly).parameters["budget"]
        assert p.default is inspect.Parameter.empty, \
            "parlay_kelly regained a default budget: a wrong notional would go silent again"

    def test_no_default_bankroll_on_build_parlays(self):
        p = inspect.signature(build_parlays).parameters["bankroll"]
        assert p.default is inspect.Parameter.empty, \
            "build_parlays regained a default bankroll"

    def test_stake_scales_with_bankroll(self):
        """THE BUG: stake was constant across bankrolls. Now it must move."""
        small, large = _staked(50.0), _staked(500.0)
        assert small > 0 and large > 0, "fixture produced no sized parlay"
        assert large > small, f"parlay stake did not grow with bankroll: {small} vs {large}"

    def test_stake_is_roughly_linear_in_bankroll(self):
        """Kelly is a FRACTION of bankroll, so 10x the bankroll is ~10x the
        stake. Contract flooring makes it inexact, hence the loose bound."""
        base, ten_x = _staked(100.0), _staked(1000.0)
        assert base > 0
        ratio = ten_x / base
        assert 8.0 <= ratio <= 12.0, f"stake/bankroll not ~linear: ratio {ratio:.2f}"

    def test_old_hardcoded_notional_is_not_reused(self):
        """A $100-sized parlay on a $10 bankroll was the live symptom."""
        at_ten = _staked(10.0)
        at_hundred = _staked(100.0)
        assert at_ten < at_hundred, \
            f"$10 bankroll still staked like a $100 one ({at_ten} vs {at_hundred})"

    def test_tiny_bankroll_drops_parlays_rather_than_phantom_staking(self):
        """build_parlays drops a parlay that sizes to zero contracts — the same
        gate singles have. Disappearing is correct; staking $11 on a $10
        bankroll was not."""
        pars = build_parlays(_pool(), bankroll=1.0)
        assert all(p.sizing.num_contracts > 0 for p in pars), \
            "a zero-contract parlay reached the card"
        assert _staked(1.0) <= 1.0, "stake exceeded a $1 bankroll"

    def test_parlay_kelly_halves_the_single_fraction(self):
        """Guard the parlay discount survives the signature change."""
        from src.models.kelly import robinhood_kelly
        single = robinhood_kelly(0.62, 0.54, budget=1000.0)
        parlay = parlay_kelly(0.62, 0.54, budget=1000.0)
        assert abs(parlay.dollar_allocation - single.dollar_allocation * 0.5) < 0.02
