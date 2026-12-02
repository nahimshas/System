"""Matchup features + prop candidate log (Dec 2 2026). LOG-ONLY: none of this
selects props yet — the tests pin that the numbers are right and that the
recording is safe, idempotent and never touches the card."""
import inspect
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from src.models import prop_matchup as pm


class _Log:
    def __init__(self, games):
        self.games = games
        self.last_game_date = max(g["date"] for g in games)


def _g(day, v, opp="1", home=True, ts=110, os_=100, mins=30.0, stat="points", et=None):
    return {"date": day, "date_et": et or day, "vals": {stat: v}, "opp_id": opp,
            "home": home, "team_score": ts, "opp_score": os_, "minutes": mins}


class TestAdjustedProbability:
    def test_identity_at_m_1(self):
        assert pm._p_at_least(3, 1.0, 2) == 1.0
        assert pm._p_at_least(1, 1.0, 2) == 0.0

    def test_counts_are_thinned_not_rounded(self):
        # The first live run multiplied 1 three by 0.80 and rounded it to a
        # miss, collapsing a 19/20 record to 38%. A thinned count keeps 80%.
        assert pm._p_at_least(1, 0.80, 1) == pytest.approx(0.80)
        assert pm._p_at_least(12, 0.95, 10) == pytest.approx(0.98, abs=0.01)

    def test_boost_adds_events(self):
        assert pm._p_at_least(0, 1.2, 1) == 0.0      # nothing to scale
        assert 0 < pm._p_at_least(1, 1.2, 2) < 0.5

    def test_no_side_is_the_complement(self):
        games = [_g("2026-11-%02d" % i, v) for i, v in enumerate([0, 1, 2, 0, 1], 1)]
        hy, n = pm._adjusted_hits(games, "points", 1, "yes", 0.9)
        hn, _ = pm._adjusted_hits(games, "points", 1, "no", 0.9)
        assert hy + hn == pytest.approx(n)


class TestOpponentFactors:
    def test_ratio_of_sums_and_shrinkage(self):
        # Player averages 10; scores 15 vs opp A, 5 vs opp B.
        games = ([_g(f"2026-10-{i:02d}", 15, opp="A") for i in range(1, 11)]
                 + [_g(f"2026-11-{i:02d}", 5, opp="B") for i in range(1, 11)])
        f = pm.opponent_factors([_Log(games)], min_games=8)["points"]
        a, na = f["A"][:2]
        b, nb = f["B"][:2]
        assert na == nb == 10
        assert 1.0 < a < 1.5 and 0.5 < b < 1.0      # shrunk toward 1
        assert a - 1 == pytest.approx(1 - b)


class TestFeatures:
    def _row(self, rung=10, side="Yes"):
        return {"player": "X Y", "stat": "points", "threshold": rung, "side": side}

    def test_back_to_back_uses_the_eastern_day(self):
        # A 7pm ET game on Dec 1 is Dec 2 in UTC; tonight is Dec 2 -> rest 1.
        games = [_g("2026-12-02", 12, et="2026-12-01")] + \
                [_g(f"2026-11-{i:02d}", 12) for i in range(10, 20)]
        f = pm.candidate_features("NBA", _Log(games), self._row(), None, True,
                                  "1", "A Team", "B Team", "2026-12-02", {})
        assert f["rest_days"] == 1 and f["back_to_back"] is True

    def test_unadjusted_recount_matches_raw_record(self):
        vals = [12, 8, 15, 10, 9, 11, 14, 7, 10, 13]
        games = [_g(f"2026-11-{i:02d}", v) for i, v in enumerate(vals, 1)]
        f = pm.candidate_features("NBA", _Log(games), self._row(10), None, None,
                                  None, "A", "B", "2026-11-20", {})
        # no game lines, no opponent factor, flat minutes -> m == 1
        assert f["adj_multiplier"] == 1.0
        assert f["adj_h"] == sum(v >= 10 for v in vals)

    def test_blowout_vote_depends_on_role(self, monkeypatch):
        monkeypatch.setattr(pm, "injuries", lambda s: {})
        game = {"spread": {"home_spread": -12.5}, "total": {"line": 220},
                "moneyline": {"home_prob": 0.85, "away_prob": 0.15}}
        def flag(mins):
            games = [_g(f"2026-11-{i:02d}", 12, mins=mins) for i in range(1, 15)]
            return pm.candidate_features("NBA", _Log(games), self._row(), game, True,
                                         None, "A", "B", "2026-12-01", {})
        assert any("starters may sit" in r for r in flag(34.0)["flag_reasons"])
        assert any("bench minutes" in r for r in flag(15.0)["flag_reasons"])

    def test_never_raises(self):
        assert pm.candidate_features("NBA", object(), {}, None, None, None, "", "", None, {}) == {}


class TestPropLog:
    @pytest.fixture
    def plog(self, tmp_path, monkeypatch):
        from src.state import prop_log
        monkeypatch.setattr(prop_log, "PROP_LOG_DIR", tmp_path / "prop_log")
        return prop_log

    def _row(self, price=0.80, shown=False, ct=None):
        ct = ct or (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
        return {"player": "A B", "prop_type": "Points Over", "rung": 10.0, "side": "Yes",
                "price": price, "shown": shown, "card_rank": 1 if shown else None,
                "commence_time": ct, "team": "T", "opponent": "O", "matchup": {"flag": "neutral"}}

    def _entries(self, plog, d="2026-12-02"):
        p = plog._shard_path(date.fromisoformat(d))
        return json.loads(p.read_text())["entries"]

    def test_idempotent_first_price_kept_shown_sticky(self, plog):
        plog.record_candidates("2026-12-02", "NBA", [self._row(0.80, shown=True)])
        plog.record_candidates("2026-12-02", "NBA", [self._row(0.83, shown=False)])
        e = self._entries(plog)
        assert len(e) == 1
        row = next(iter(e.values()))
        assert row["price"] == 0.83 and row["price_at_first"] == 0.80
        assert row["shown"] is True and row["card_rank"] == 1

    def test_game_lock(self, plog):
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        plog.record_candidates("2026-12-02", "NBA", [self._row(0.80, ct=past)])
        plog.record_candidates("2026-12-02", "NBA", [self._row(0.60, ct=past)])
        assert next(iter(self._entries(plog).values()))["price"] == 0.80

    def test_settle_grades_with_the_card_grader(self, plog, monkeypatch):
        plog.record_candidates("2026-12-01", "NBA", [self._row()])
        import src.data.prop_outcomes as po
        monkeypatch.setattr(po, "check_prop_outcomes", lambda props, d: [
            {"player": "A B", "prop_type": "Points Over", "side": "Yes",
             "market_line": 10.0, "actual_stat": 12, "hit": True}])
        assert plog.settle(date(2026, 12, 2)) == 1
        row = next(iter(self._entries(plog, "2026-12-01").values()))
        assert row["hit"] is True and row["actual"] == 12 and row["outcome_graded"]
        assert plog.settle(date(2026, 12, 2)) == 0   # already graded

    def test_never_raises(self, plog):
        assert plog.record_candidates("not-a-date", "NBA", [self._row()]) == 0


def test_selector_logs_every_candidate_without_changing_the_card():
    from src.models import prop_hit_rate
    src = inspect.getsource(prop_hit_rate.select_props)
    assert "_stamp_and_log(" in src
    # logging happens after the card is chosen and inside a try
    assert src.index("_stamp_and_log(") > src.index("used_players.add(who)")


def test_main_grades_the_candidate_log():
    import src.main as m
    assert "_settle_prop_log(today)" in inspect.getsource(m)


class TestPositionFactors:
    def _games(self, opp, v, n, start=1):
        return [_g(f"2026-11-{i:02d}", v, opp=opp) for i in range(start, start + n)]

    def test_thin_split_stays_near_the_team_number(self):
        # Centers score 50% more vs A over just 2 games; the team overall is 1.10.
        center = _Log(self._games("A", 15, 2) + self._games("B", 10, 10, 3))
        general = {"points": {"A": (1.10, 200)}}
        f = pm.opponent_factors_by_position([(center, "C")], general, min_games=8)
        val, n = f["points"][("A", "C")][:2]
        assert n == 2
        # raw is 30/21.7 = 1.38 on ~22 points; with points' lumpiness the
        # pseudo-events (30 x dispersion) dominate, so it stays near 1.10
        disp = {"points": 4.0}
        val4 = pm.opponent_factors_by_position([(center, "C")], general, 8, disp)["points"][("A", "C")][0]
        assert 1.10 < val4 < 1.15
        assert val4 < val                 # lumpier stat -> stronger pull

    def test_last_season_is_excluded(self):
        games = self._games("A", 30, 10)
        for g in games:
            g["season_idx"] = 2
        games += self._games("B", 10, 10, 11)
        f = pm.opponent_factors([_Log(games)], min_games=8)
        assert "A" not in f.get("points", {})

    def test_flag_uses_position_factor_when_present(self, monkeypatch):
        monkeypatch.setattr(pm, "injuries", lambda s: {})
        games = [_g(f"2026-11-{i:02d}", 12) for i in range(1, 15)]
        row = {"player": "X Y", "stat": "points", "threshold": 10, "side": "Yes"}
        general = {"points": {"1": (1.00, 300)}}
        pos = {"points": {("1", "C"): (1.20, 60, 700.0, 840.0, 3.1)}}
        f = pm.candidate_features("NBA", _Log(games), row, None, None, "1", "A", "B",
                                  "2026-12-01", general, pos, position="C", position_group="C")
        assert f["opp_factor"] == 1.00 and f["opp_factor_pos"] == 1.20
        assert f["opp_factor_used"] == 1.20 and f["opp_factor_source"] == "position"
        assert any("to centers" in r for r in f["flag_reasons"])
        assert f["adj_parts"]["opp"] == 1.15          # clamped part
        # no split -> general drives it
        f2 = pm.candidate_features("NBA", _Log(games), row, None, None, "1", "A", "B",
                                   "2026-12-01", general, {}, position="C", position_group="C")
        assert f2["opp_factor_source"] == "general" and f2["opp_factor_used"] == 1.00


def test_position_groups_cover_every_prop_league():
    from src.data.player_logs import POSITION_GROUPS
    from src.data.kalshi_props import PROP_SERIES
    assert set(PROP_SERIES) <= set(POSITION_GROUPS)


class TestEventShrinkAndLuck:
    """Dec 2 2026: centers vs MIN read -16% threes off a 5-three gap (noise
    alone +-21%). Shrinkage is now in events (scaled by each stat's
    lumpiness) and the opponent only votes when the gap is beyond luck."""

    def _centers_vs_min(self):
        # 35 center-games vs MIN, expected ~22.8 threes, made 18.
        logs = []
        for i in range(35):
            g_min = _g("2026-11-01", 0 if i >= 18 else 1, opp="MIN", stat="threes")
            rest = [_g(f"2026-11-{d:02d}", 1 if (d + i) % 3 else 0, opp="X", stat="threes")
                    for d in range(2, 14)]
            logs.append(_Log([g_min] + rest))
        return logs

    def test_rare_stat_gap_is_not_significant(self):
        logs = self._centers_vs_min()
        disp = pm.stat_dispersion(logs)
        f = pm.opponent_factors(logs, 8, disp)["threes"]["MIN"]
        factor, n, exp_, act, z = f
        assert n == 35 and act == 18
        assert abs(z) < pm.FLAG_OPP_MIN_Z

    def test_no_vote_without_significance(self, monkeypatch):
        monkeypatch.setattr(pm, "injuries", lambda s: {})
        games = [_g(f"2026-11-{i:02d}", 1, stat="threes") for i in range(1, 15)]
        row = {"player": "B L", "stat": "threes", "threshold": 1, "side": "Yes"}
        noisy = {"threes": {"MIN": (0.84, 35, 22.8, 18.0, -1.0)}}
        f = pm.candidate_features("NBA", _Log(games), row, None, None, "MIN", "A", "B",
                                  "2026-12-01", noisy)
        assert f["opp_factor_significant"] is False
        assert not any("opponent" in r for r in f["flag_reasons"])
        loud = {"threes": {"MIN": (0.84, 300, 230.0, 190.0, -2.6)}}
        f2 = pm.candidate_features("NBA", _Log(games), row, None, None, "MIN", "A", "B",
                                   "2026-12-01", loud)
        assert any("opponent holds threes" in r for r in f2["flag_reasons"])

    def test_dispersion_floors_at_one_and_sees_lumpy_stats(self):
        pts = [_g(f"2026-11-{i:02d}", v) for i, v in enumerate([4, 22, 9, 30, 12, 2, 25, 14, 8, 19], 1)]
        d = pm.stat_dispersion([_Log(pts)])
        assert d["points"] > 2


def test_weak_position_split_falls_back_to_the_team_number(monkeypatch):
    """Centers vs MIN threes: split z -1.0 (luck), team z -2.2 (real). The
    flag must quote the team's -11%, not '-16% to centers'."""
    monkeypatch.setattr(pm, "injuries", lambda s: {})
    games = [_g(f"2026-11-{i:02d}", 1, stat="threes") for i in range(1, 15)]
    row = {"player": "B L", "stat": "threes", "threshold": 1, "side": "Yes"}
    general = {"threes": {"MIN": (0.886, 242, 314.3, 275.0, -2.21)}}
    pos = {"threes": {("MIN", "C"): (0.845, 35, 22.8, 18.0, -1.0)}}
    f = pm.candidate_features("NBA", _Log(games), row, None, None, "MIN", "A", "B",
                              "2026-12-01", general, pos, position="C", position_group="C")
    assert f["opp_factor_source"] == "general" and f["opp_factor_used"] == 0.886
    assert f["opp_factor_pos"] == 0.845                 # still recorded
    assert any(r == "opponent holds threes to -11%" for r in f["flag_reasons"])
