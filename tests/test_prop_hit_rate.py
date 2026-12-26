"""Hit-rate prop selection: the estimator, the rung grading, and the guards.

The grading test is the important one. A Kalshi rung "10+" resolves YES at
`actual >= 10`, and the legacy sportsbook rule (`actual > line`) is off by one
for every rung and fully inverted for a No side — the same shape as the spread
sign bug: right by luck sometimes, wrong the rest of the time.
"""
import inspect
import unittest
from unittest import mock

import pytest

from src.data import player_logs
from src.data.kalshi_props import PROP_SERIES, series_ticker, stat_key
from src.models.prop_hit_rate import (BLEND_BELOW_GAMES, MIN_EDGE_PP,
                                      MIN_GAMES, _wilson_lower, evaluate)
from src.models.props_analyzer import PropPick
from src.sports.registry import REGISTRY
from src.state.manager import prop_to_dict


class TestEstimator:

    def test_add_one_miss_matches_the_users_definition(self):
        """19/19 -> 0.950 (19/20), the 'add one game and one miss' rule."""
        assert evaluate(19, 19, 0.86)["model_prob"] == pytest.approx(0.95)

    def test_perfect_streak_is_never_treated_as_certain(self):
        """The most dangerous input: a perfect record maximises claimed edge
        exactly where the sample can least support it."""
        for n in (8, 19, 40):
            assert evaluate(n, n, 0.5)["model_prob"] < 1.0

    def test_edge_uses_the_price_unchanged(self):
        """The price does NOT move when we shrink our own estimate:
        19/19 at 86c is 0.95 - 0.86 = +9pp, not +11pp."""
        assert evaluate(19, 19, 0.86)["edge"] == pytest.approx(0.09, abs=1e-9)

    def test_add_one_miss_encodes_sample_size_on_its_own(self):
        """This is why no second confidence mechanism is needed: the shrink is
        monotonic in n for perfect records, and harshest where n is smallest."""
        prev = -1.0
        for n in (4, 8, 12, 19, 40):
            est = evaluate(n, n, 0.0)["model_prob"]
            assert est > prev, f"{n}/{n} did not increase"
            prev = est
        assert evaluate(8, 8, 0.0)["model_prob"] == pytest.approx(8 / 9)
        assert evaluate(40, 40, 0.0)["model_prob"] == pytest.approx(40 / 41)

    def test_a_record_with_a_miss_can_outrank_a_short_perfect_streak(self):
        """⚠️ THE ORDERING BUG THIS PINS. 19/20 is better evidence than 8/8, so
        19/21 = 0.9048 must rank above 8/9 = 0.8889. Ranking on the Wilson
        bound inverted this, because for a PERFECT record the bound collapses
        to exactly h/(n+1) while any record with a miss takes a further
        2-6pp haircut. Four perfect streaks filled the five-slot NBA card."""
        better = evaluate(19, 20, 0.70)
        shorter = evaluate(8, 8, 0.70)
        assert better["model_prob"] == pytest.approx(19 / 21)
        assert shorter["model_prob"] == pytest.approx(8 / 9)
        assert better["score"] > shorter["score"], \
            "a 19/20 record must outrank an 8-game perfect streak"

    def test_rank_key_is_one_miss_prob_then_growth(self):
        """User's spec (Dec 2 2026): rank by h/(n+1) first, Kelly growth only
        to break ties. Edge still GATES and never ranks."""
        ev = evaluate(19, 19, 0.76)
        assert ev["score"] == (pytest.approx(19 / 20), pytest.approx(19 / 20),
                               pytest.approx(ev["growth"]))
        # Higher one-miss-added probability wins even on a lower growth score.
        a = evaluate(20, 20, 0.79)   # 0.952, smaller edge
        b = evaluate(15, 15, 0.73)   # 0.9375, bigger growth
        assert b["growth"] > a["growth"]
        assert a["score"] > b["score"]
        # Equal probability -> growth decides.
        cheap, dear = evaluate(15, 15, 0.70), evaluate(15, 15, 0.80)
        assert cheap["score"][0] == dear["score"][0]
        assert cheap["score"] > dear["score"]

    def test_rank_key_reads_dicts_and_objects_alike(self):
        from src.models.prop_hit_rate import rank_key
        from types import SimpleNamespace
        d = {"model_prob": 0.9, "growth": 0.05}
        o = SimpleNamespace(model_prob=0.9, growth=0.05)
        assert rank_key(d) == rank_key(o) == (0.9, 0.9, 0.05)
        assert rank_key({"model_prob": 0.9}) < rank_key(d)   # missing growth ranks last


class TestPropDisplayOrder:
    """The page must show props in rank_key order. It used to re-sort by
    HIGH/MEDIUM then edge — Dec 2 2026 that sent Duncan Robinson (#2 by
    growth, MEDIUM label) to the bottom of the NBA tab."""

    def _props(self):
        mk = lambda name, q, g, conf, edge: {
            "sport": "NBA", "player": name, "prop_type": "Points Over",
            "model_prob": q, "growth": g, "confidence": conf,
            "edge": edge, "edge_pct": edge * 100, "locked": False}
        return [mk("Wolf", 0.9375, 0.143, "HIGH", 0.208),
                mk("Johnson", 0.8696, 0.106, "HIGH", 0.200),
                mk("NAW", 0.9524, 0.107, "HIGH", 0.162),
                mk("Robinson", 0.9286, 0.139, "MEDIUM", 0.209),
                mk("KAT", 0.9524, 0.110, "HIGH", 0.162)]

    def test_generator_orders_by_rank_key(self):
        import inspect
        from src.report import generator
        src = inspect.getsource(generator)
        assert "rank_key as _prop_rank" in src
        assert 'p.get("confidence") == "HIGH" else 1, -p.get("edge_pct"' not in src

    def test_expected_order(self):
        from src.models.prop_hit_rate import rank_key
        order = [p["player"] for p in sorted(self._props(), key=rank_key, reverse=True)]
        assert order == ["KAT", "NAW", "Wolf", "Robinson", "Johnson"]

    def test_merge_fills_slots_in_rank_order(self):
        from src.state import manager
        _s, _p, props, _w = manager.merge_picks(
            {"props": []}, [], [], self._props(), allow_replace=True)
        assert [p["player"] for p in props] == ["KAT", "NAW", "Wolf", "Robinson", "Johnson"]

    def test_merge_replacement_rule(self):
        from src.state.manager import _prop_beats
        assert _prop_beats((0.95, 0.01), (0.94, 0.20))        # +1pp beats growth
        assert not _prop_beats((0.943, 0.50), (0.94, 0.01))   # under 0.5pp: keep
        assert _prop_beats((0.94, 0.20), (0.94, 0.10))        # tie -> growth
        assert not _prop_beats((0.94, 0.10), (0.94, 0.10))

    def test_growth_prefers_high_probability_over_bigger_shakier_edge(self):
        """The property the spec asked for and ranking-by-edge destroyed:
        20/20 at 78c (+17.2pp, 95%) must outrank 14/17 at 60c (+17.8pp, 78%)
        even though the second has the larger edge."""
        safe = evaluate(20, 20, 0.78)
        shaky = evaluate(14, 17, 0.60)
        assert shaky["edge"] > safe["edge"], "fixture no longer tests the case"
        assert safe["score"] > shaky["score"], \
            "growth ranking failed to prefer the higher-probability pick"

    def test_growth_refuses_a_non_positive_edge(self):
        from src.models.prop_hit_rate import kelly_growth
        assert kelly_growth(0.50, 0.60) == float("-inf")
        assert kelly_growth(0.60, 0.60) == float("-inf")

    def test_growth_handles_degenerate_prices_without_raising(self):
        from src.models.prop_hit_rate import kelly_growth
        for q, p in ((0.9, 0.0), (0.9, 1.0), (0.9, -0.1), (1.0, 0.5)):
            assert isinstance(kelly_growth(q, p), float)

    def test_wilson_is_computed_but_does_not_decide(self):
        """Kept as a persisted diagnostic, removed from ranking and gating."""
        import src.models.prop_hit_rate as m
        sel = inspect.getsource(m).split("def select_props")[1]
        for banned in ('ev["score"] > 0', 'conservative_prob"] >',
                       'conservative_prob"] <'):
            assert banned not in sel, f"Wilson bound used as a gate: {banned!r}"
        assert evaluate(19, 19, 0.5)["conservative_prob"] > 0

    def test_lower_bound_still_monotonic_as_a_diagnostic(self):
        prev = -1.0
        for n in (8, 12, 20, 40, 80):
            q = _wilson_lower(n, n)
            assert q > prev
            prev = q

    def test_wilson_handles_zero_games(self):
        assert _wilson_lower(0, 0) == 0.0


class TestRungGrading:
    """`actual >= rung` for Yes, `actual < rung` for No."""

    @staticmethod
    def _grade(actual, rung, side):
        cleared = actual >= rung
        return cleared if str(side).lower() == "yes" else (not cleared)

    @pytest.mark.parametrize("actual,rung,side,expected", [
        (10, 10, "Yes", True),    # exactly ON the rung is a WIN for Yes
        (9,  10, "Yes", False),
        (14, 10, "Yes", True),
        (10, 10, "No",  False),   # ...and a LOSS for No
        (9,  10, "No",  True),
        (0,   1, "No",  True),
    ])
    def test_rung_semantics(self, actual, rung, side, expected):
        assert self._grade(actual, rung, side) is expected

    def test_legacy_rule_would_be_wrong_on_the_rung(self):
        """Pins WHY the grader needed changing: the old `actual > line` call
        marks a contract that settled YES as a loss."""
        actual, rung = 10, 10
        assert (actual > rung) is False          # legacy: miss
        assert self._grade(actual, rung, "Yes")  # truth: hit

    def test_grader_dispatches_on_side(self):
        """The real grader must branch on `side`, not just the line."""
        import src.data.prop_outcomes as po
        src = inspect.getsource(po.check_prop_outcomes)
        assert 'prop.get("side")' in src
        assert "actual_stat >= market_line" in src


class TestOneMapNoDuplicates:

    def test_prop_series_entries_are_ticker_and_stat(self):
        for sport, series in PROP_SERIES.items():
            for label, entry in series.items():
                assert isinstance(entry, tuple) and len(entry) == 2, \
                    f"{sport}/{label} is not a (ticker, stat) pair"

    def test_every_stat_key_exists_in_stat_columns(self):
        """A stat key with no column silently yields no sample forever."""
        for sport, series in PROP_SERIES.items():
            cols = dict(player_logs.STAT_COLUMNS.get(sport) or {})
            cols.update(player_logs.DERIVED_STATS.get(sport) or {})   # e.g. dd_categories
            for label, (ticker, stat) in series.items():
                if stat is None:
                    continue
                assert stat in cols, f"{sport}/{label}: '{stat}' missing from STAT_COLUMNS/DERIVED_STATS"

    def test_accessors_agree_with_the_map(self):
        assert series_ticker("NHL", "Goals Over") == "KXNHLGOAL"
        assert stat_key("NHL", "Goals Over") == "goals"
        assert stat_key("MLB", "HRR Over") is None     # priced, no sample

    def test_espn_paths_are_derived_not_redeclared(self):
        """player_logs and prop_outcomes must both reuse the canonical table."""
        from src.data.outcome_checker import ESPN_SPORT_PATHS
        from src.data.prop_outcomes import ESPN_PATHS_BY_SPORT
        assert ESPN_PATHS_BY_SPORT == dict(ESPN_SPORT_PATHS)
        for sport in player_logs.STAT_COLUMNS:
            assert player_logs.espn_path(sport) == ESPN_SPORT_PATHS.get(sport)

    def test_every_has_props_sport_can_actually_produce_props(self):
        """A registry flag without a series/stat map is a sport that shows an
        empty props section forever and looks like 'no games'."""
        for slug, entry in REGISTRY.items():
            if not entry.caps.has_props:
                continue
            label = entry.label
            assert label in PROP_SERIES, f"{label}: has_props but no PROP_SERIES"
            assert label in player_logs.STAT_COLUMNS, \
                f"{label}: has_props but no STAT_COLUMNS"

    def test_settlement_exists_for_every_has_props_sport(self):
        """Produced + displayed + never graded looks exactly like no props."""
        from src.data.prop_outcomes import NFL_STAT_KEY, NHL_STAT_KEY
        import src.data.prop_outcomes as po
        src = inspect.getsource(po.check_prop_outcomes)
        maps = {"NHL": NHL_STAT_KEY, "NFL": NFL_STAT_KEY}
        for slug, entry in REGISTRY.items():
            if not entry.caps.has_props:
                continue
            label = entry.label
            if label in ("NBA", "MLB"):
                assert f'sport == "{label}"' in src
                continue
            assert label in src or 'sport in ("NHL", "NFL")' in src
            km = maps.get(label)
            assert km, f"{label}: no box-score key map"
            for prop_label in PROP_SERIES[label]:
                if stat_key(label, prop_label) is None:
                    continue
                assert prop_label in km, \
                    f"{label}/{prop_label}: produced but has no settlement key"


class TestSerialisation:

    def test_hit_rate_fields_survive_state_round_trip(self):
        """A code-only re-render rebuilds every card from state, so a field
        missing from prop_to_dict silently reverts the card."""
        p = PropPick(
            sport="NBA", player="X", team="T", opponent="O",
            prop_type="Points Over", model_line=16.7, market_line=10,
            market_prob=0.76, model_prob=0.95, edge=0.19,
            odds_display="76c", book="kalshi", confidence="HIGH", note="",
            side="Yes", hit_count=19, games_played=19, hit_rate=1.0,
            conservative_prob=0.95, price=0.76, mid_price=0.75,
            last_game_counted="2026-11-29", depth=120.0, volume=5.0,
        )
        d = prop_to_dict(p)
        for field in ("side", "hit_count", "games_played", "hit_rate",
                      "conservative_prob", "price", "mid_price",
                      "last_game_counted", "depth", "volume"):
            assert field in d, f"{field} not serialised"
        assert d["side"] == "Yes"
        assert d["hit_count"] == 19
        assert d["market_line"] == 10


class TestDepthIsNotASelector:

    def test_depth_never_gates_a_candidate(self):
        """Measured: median resting size is 50 for bench players vs 145 for
        stars, so depth is a popularity proxy. It is logged, never selected on.
        """
        import src.models.prop_hit_rate as m
        src = inspect.getsource(m)
        sel = src.split("def select_props")[1]
        for bad in ("depth >=", "depth >", "depth <", "MIN_DEPTH",
                    "volume >=", "volume >"):
            assert bad not in sel, f"depth/volume used as a filter: {bad!r}"


class TestGuards:

    def test_min_games_is_a_real_floor(self):
        assert MIN_GAMES >= 8
        assert BLEND_BELOW_GAMES >= MIN_GAMES

    def test_freshness_rejects_a_lagging_log(self):
        log = player_logs.PlayerLog("1", "NBA", {"points": [1.0]}, ["2026-11-28"])
        assert not player_logs.is_fresh(log, "2026-11-29")
        assert player_logs.is_fresh(log, "2026-11-28")

    def test_freshness_fails_open_when_schedule_unknown(self):
        """An alert that fires every day is one nobody reads."""
        log = player_logs.PlayerLog("1", "NBA", {"points": [1.0]}, ["2026-11-28"])
        assert player_logs.is_fresh(log, None)

    def test_empty_log_is_not_fresh(self):
        log = player_logs.PlayerLog("1", "NBA", {}, [])
        assert not player_logs.is_fresh(log, "2026-11-29")

    def test_select_props_returns_empty_on_no_games(self):
        from src.models.prop_hit_rate import select_props
        assert select_props("NBA", [], max_picks=5) == []


# ---------------------------------------------------------------------------
# Placeable sides  (Dec 1 2026)
#
# The user cannot place a No bet on an NBA prop in the broker's app. Kalshi's
# API quotes no_ask_dollars on every one of those markets, so this restriction
# is INVISIBLE in the feed — it has to be stated, and therefore it has to be
# tested, or a card full of unplaceable paper picks looks exactly like a card
# of real ones.
# ---------------------------------------------------------------------------
class TestTradableSides(unittest.TestCase):

    def test_nba_is_yes_only(self):
        from src.data.kalshi_props import tradable_sides
        self.assertEqual(tradable_sides("NBA"), ("Yes",))

    def test_case_insensitive(self):
        from src.data.kalshi_props import tradable_sides
        self.assertEqual(tradable_sides("nba"), tradable_sides("NBA"))

    def test_unlisted_sport_keeps_both_sides(self):
        """Fails OPEN. A sport added later must not silently lose half its
        ladder because nobody remembered to list it."""
        from src.data.kalshi_props import tradable_sides
        for sport in ("NHL", "NFL", "MLB", "WNBA", "SOMETHING_NEW"):
            self.assertEqual(tradable_sides(sport), ("Yes", "No"), sport)

    def test_ladder_drops_the_unplaceable_side(self):
        """The filter lives in the ladder, not the card, so an unplaceable
        side cannot reach the selector, the shadow log or the grader."""
        import src.data.kalshi_props as kp

        market = {
            "ticker": "KXNBAPTS-26DEC01INDCLE-MAXEY-4",
            "yes_sub_title": "Tyrese Maxey: 4+",
            "yes_ask_dollars": "0.6100",
            "no_ask_dollars": "0.4100",
            "yes_bid_dollars": "0.5900",
            "yes_ask_size_fp": "10", "yes_bid_size_fp": "10",
            "volume_fp": "100", "open_interest_fp": "100",
        }
        games = [{"game_id": "26DEC01INDCLE", "game": "Indiana at Cleveland",
                  "home_team": "Cleveland Cavaliers", "away_team": "Indiana Pacers",
                  "commence_time": "2026-12-02T00:00:00Z"}]

        with mock.patch.object(kp, "enabled", return_value=True), \
             mock.patch.object(kp, "fetch_open_markets", return_value=[market]), \
             mock.patch.object(kp, "_game_code", return_value="26DEC01INDCLE"), \
             mock.patch.dict(kp.PROP_SERIES,
                             {"NBA": {"Assists Over": ("KXNBAAST", "assists")}},
                             clear=False):
            rows = kp.fetch_prop_ladder("NBA", games)
        self.assertTrue(rows, "the Yes side should still be a candidate")
        self.assertEqual({r["side"] for r in rows}, {"Yes"})

    def test_ladder_keeps_both_sides_where_allowed(self):
        """Same market, a sport with no restriction: both rows survive. Pins
        that the filter is per-sport and not a blanket No ban."""
        import src.data.kalshi_props as kp

        market = {
            "ticker": "KXNHLAST-26DEC01MINVAN-ZUCC-1",
            "yes_sub_title": "Mats Zuccarello: 1+",
            "yes_ask_dollars": "0.3600",
            "no_ask_dollars": "0.6600",
            "yes_bid_dollars": "0.3400",
            "yes_ask_size_fp": "10", "yes_bid_size_fp": "10",
            "volume_fp": "100", "open_interest_fp": "100",
        }
        games = [{"game_id": "26DEC01MINVAN", "game": "Minnesota at Vancouver",
                  "home_team": "Vancouver Canucks", "away_team": "Minnesota Wild",
                  "commence_time": "2026-12-02T03:00:00Z"}]

        with mock.patch.object(kp, "enabled", return_value=True), \
             mock.patch.object(kp, "fetch_open_markets", return_value=[market]), \
             mock.patch.object(kp, "_game_code", return_value="26DEC01MINVAN"), \
             mock.patch.dict(kp.PROP_SERIES,
                             {"NHL": {"Assists Over": ("KXNHLAST", "assists")}},
                             clear=False):
            rows = kp.fetch_prop_ladder("NHL", games)
        self.assertEqual({r["side"] for r in rows}, {"No"},
                         "only the No side is inside the 55-97c price band here")


# ---------------------------------------------------------------------------
# Re-run merge identity  (Dec 1 2026)
#
# _prop_key used to be `player|prop_type`. On Kalshi's ladder that names a
# player-stat, not a bet, so a subsequent run refreshed one bet INTO another:
# side "No" kept, rung/probability/edge/signal taken from a "Yes" row. Every
# number on the card came from a different bet, and nothing warned.
# ---------------------------------------------------------------------------
def _morning_prop(**kw):
    base = {"player": "Mats Zuccarello", "prop_type": "Assists Over",
            "sport": "NHL", "side": "No", "market_line": 1.0, "price": 0.66,
            "model_prob": 0.875, "hit_count": 14, "games_played": 15,
            "edge": 0.215, "edge_pct": 21.5, "confidence": "MEDIUM",
            "commence_time": "2099-01-01T00:00:00Z",
            "signals": ["Stayed under 1 in 14 of 15 games"]}
    base.update(kw)
    return base


def _merge(morning, fresh, allow_replace=False):
    from src.state.manager import merge_picks
    state = {"singles": [], "parlays": [], "props": [dict(m) for m in morning],
             "singles_display": []}
    _, _, out, _ = merge_picks(state, [], [], fresh, all_fresh_singles=[],
                               allow_replace=allow_replace)
    return out


def test_prop_key_includes_side_and_rung():
    from src.state.manager import _prop_key
    a = _morning_prop()
    b = _morning_prop(side="Yes", market_line=2.0)
    assert _prop_key(a) != _prop_key(b)


def test_legacy_rows_without_side_still_match_each_other():
    from src.state.manager import _prop_key
    a = {"player": "X", "prop_type": "Points Over"}
    assert _prop_key(a) == _prop_key(dict(a))


def test_refresh_never_mixes_two_bets():
    fresh = _morning_prop(side="Yes", market_line=2.0, price=0.58,
                          model_prob=0.70, hit_count=7, games_played=9,
                          edge=0.12, signals=["Hit 2+ in 7 of 9 games"])
    out = _merge([_morning_prop()], [fresh])
    assert len(out) == 1
    p = out[0]
    # Every field from the SAME bet — the morning one.
    assert (p["side"], p["market_line"], p["price"], p["hit_count"],
            p["model_prob"]) == ("No", 1.0, 0.66, 14, 0.875)
    assert p["signals"][0].startswith("Stayed under")


def test_refresh_of_same_bet_updates_price_and_record_together():
    fresh = _morning_prop(price=0.62, edge=0.255, edge_pct=25.5,
                          hit_count=15, games_played=16)
    p = _merge([_morning_prop()], [fresh])[0]
    assert (p["price"], p["hit_count"], p["games_played"]) == (0.62, 15, 16)


def test_merge_fill_never_puts_one_player_on_the_card_twice():
    morning = [_morning_prop()]
    other_rung = _morning_prop(side="Yes", market_line=2.0, price=0.58)
    new_player = _morning_prop(player="Evan Bouchard", side="Yes")
    out = _merge(morning, [other_rung, new_player])
    players = [p["player"] for p in out]
    assert players.count("Mats Zuccarello") == 1
    assert "Evan Bouchard" in players


def test_replacement_never_picks_a_player_already_on_the_card():
    morning = [_morning_prop(),
               _morning_prop(player="Evan Bouchard", side="Yes", edge=0.05)]
    # A much better Zuccarello rung must not replace Bouchard's slot.
    better_zucc = _morning_prop(side="Yes", market_line=2.0, edge=0.40,
                                confidence="HIGH")
    out = _merge(morning, [better_zucc], allow_replace=True)
    assert [p["player"] for p in out].count("Mats Zuccarello") == 1


# ---------------------------------------------------------------------------
# Card dropdown  (Dec 1 2026)
#
# The teal headline only opens when the pick carries a narrative/context.
# The selector shipped without them, so every new card had a dead headline —
# caught by the user comparing against the live card, not by any test.
# ---------------------------------------------------------------------------
def _render_prop_card(prop):
    from types import SimpleNamespace
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader("src/report/templates"))
    report = SimpleNamespace(prop_last_result={})
    mod = env.get_template("report_spa.html").make_module(vars={"report": report})
    return str(mod.prop_card(prop, "", ""))


def _hit_rate_prop(**kw):
    p = {"sport": "NBA", "player": "Devin Booker", "team": "Phoenix Suns",
         "opponent": "Los Angeles Clippers", "prop_type": "Threes Over",
         "model_line": 2.1, "market_line": 1.0, "confidence": "HIGH",
         "commence_time": "", "side": "Yes", "hit_count": 16,
         "games_played": 19, "hit_rate": 0.842, "price": 0.60,
         "model_prob": 0.80, "edge_pct": 20.0, "odds_display": "60c",
         "note": "", "locked": False, "prop_stat_avg": None,
         "narrative": "Devin Booker has gone 1+ threes in 16 of 19 games.",
         "context": ["Last 5 games: 2, 5, 2, 2, 1 threes (5 of 5 hit)"]}
    p.update(kw)
    return p


def test_hit_rate_card_headline_opens_a_dropdown():
    html = _render_prop_card(_hit_rate_prop())
    assert "context-toggle" in html
    assert "Last 5 games: 2, 5, 2, 2, 1" in html
    assert "16 of 19 games" in html


def test_card_without_context_has_no_dead_toggle():
    html = _render_prop_card(_hit_rate_prop(narrative="", context=[]))
    assert "context-toggle" not in html


def test_selector_writes_the_dropdown():
    """Source-level guard: if select_props stops setting these, every card
    silently loses its dropdown again."""
    import inspect
    import src.models.prop_hit_rate as m
    src = inspect.getsource(m.select_props)
    assert "pick.narrative" in src and "pick.context" in src


def test_card_puts_the_players_team_first():
    from src.models.prop_hit_rate import _orient_teams
    row = {"home_team": "Los Angeles Clippers", "away_team": "Phoenix Suns"}
    assert _orient_teams(row, "Phoenix Suns") == ("Phoenix Suns", "Los Angeles Clippers")
    assert _orient_teams(row, "Los Angeles Clippers") == ("Los Angeles Clippers", "Phoenix Suns")
    # Unknown team: fall back to home/away, never drop a name.
    assert _orient_teams(row, "") == ("Los Angeles Clippers", "Phoenix Suns")


# ---------------------------------------------------------------------------
# Live card badge (the ✅ 8 / 4 pill and the stat bar)  (Dec 1 2026)
#
# Three bugs here, all invisible until a game ends: the PWA asked for one
# MORE than a Kalshi rung (ceil(4 + eps) = 5), ignored the No side (a No that
# won showed ❌), and fetched an MLB box score for every non-NBA card (every
# NHL/NFL prop would have read "DNP"). Tested by RUNNING the shipped JS.
# ---------------------------------------------------------------------------
import json as _json
import re as _re
import shutil as _shutil
import subprocess as _subprocess

_JS_PATH = "src/report/templates/_report_js.html"


def _js_func(src, name):
    i = src.index("function " + name + "(")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(name)


def _run_js(body):
    node = _shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = open(_JS_PATH, encoding="utf-8").read()
    keys = _re.search(r"var PROP_STAT_KEY_BY_SPORT = \{.*?\n  \};", src, _re.S).group(0)
    sfx = _re.search(r"var PROP_NAME_SUFFIX = \{.*?\};", src).group(0)
    parts = [keys, sfx]
    for fn in ("stripAccents", "propNameKey", "propTranslit", "propResolveName",
               "propBoxTarget", "propNameMatch", "getSummedPlayerStat", "propOutcome"):
        parts.append(_js_func(src, fn))
    for dep in set(_re.findall(r"(\w+)\(", _js_func(src, "propNameMatch"))):
        if ("function " + dep + "(" in src and dep != "propNameMatch"
                and dep != "stripAccents"):
            parts.insert(0, _js_func(src, dep))
    out = _subprocess.run([node, "-e", "\n".join(parts) + "\n" + body],
                          capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return _json.loads(out.stdout)


@pytest.mark.parametrize("stat,rung,side,won", [
    (4, 4, "Yes", True),    # exactly on the rung WINS — the old rule said ❌
    (3, 4, "Yes", False),
    (0, 1, "No",  True),    # stayed under — the old rule said ❌
    (1, 1, "No",  False),
    (8, 3.5, "",  True),    # legacy half-point card unchanged
    (3, 3.5, "",  False),
])
def test_live_badge_grades_the_rung_like_the_settler(stat, rung, side, won):
    r = _run_js(f"console.log(JSON.stringify(propOutcome({stat},{rung},0,'{side}')))")
    assert r["won"] is won


def test_live_badge_sums_nhl_points_across_keys():
    summary = {"boxscore": {"players": [{"statistics": [
        {"keys": ["goals", "assists"], "athletes": [
            {"athlete": {"displayName": "Steven Stamkos"}, "stats": ["1", "1"]}]}]}]}}
    r = _run_js("var s=" + _json.dumps(summary) + ";"
                "console.log(JSON.stringify(getSummedPlayerStat(s,'Steven Stamkos',"
                "PROP_STAT_KEY_BY_SPORT.NHL['Points Over'])))")
    assert r == 2


def test_live_badge_absent_player_is_null_not_zero():
    """null renders DNP; 0 would render a loss on a Yes and a WIN on a No."""
    r = _run_js("console.log(JSON.stringify(getSummedPlayerStat({boxscore:{players:[]}},"
                "'Nobody',['goals'])))")
    assert r is None


def test_every_nhl_nfl_prop_has_live_badge_keys():
    """Derived wiring check: a prop the board can show must be readable live."""
    src = open(_JS_PATH, encoding="utf-8").read()
    block = _re.search(r"var PROP_STAT_KEY_BY_SPORT = \{.*?\n  \};", src, _re.S).group(0)
    for sport in ("NHL", "NFL"):
        for label in PROP_SERIES.get(sport, {}):
            assert f'"{label}"' in block, f"{sport} {label} has no live-badge key"


def test_live_badge_summary_url_is_not_a_hardcoded_sport_pair():
    src = open(_JS_PATH, encoding="utf-8").read()
    body = src[src.index("function applyPropCards("):]
    body = body[:body.index("// ── Main refresh loop")]
    assert 'sport === "NBA" ? "basketball/nba" : "baseball/mlb"' not in body
    assert "ESPN[sport]" in body


def test_nfl_touchdowns_never_count_passing_tds():
    """Kalshi pays on TDs the player SCORES; a passing TD is the receiver's."""
    from src.data.player_logs import STAT_COLUMNS
    from src.data.prop_outcomes import NFL_STAT_KEY
    assert "passingTouchdowns" not in STAT_COLUMNS["NFL"]["touchdowns"]
    assert "passingTouchdowns" not in NFL_STAT_KEY["Touchdowns Over"]
    src = open(_JS_PATH, encoding="utf-8").read()
    nfl_td = _re.search(r'"Touchdowns Over":\s*\[(.*?)\]', src, _re.S).group(1)
    assert "passingTouchdowns" not in nfl_td


@pytest.mark.parametrize("sport,period,clock,expected", [
    ("NBA", 3, 304, "Q3 5:04"),
    ("NFL", 2, 61,  "Q2 1:01"),     # NFL props exist since Dec 1 2026
    ("NHL", 2, 730, "P2 12:10"),
    ("NHL", 4, 89,  "OT 1:29"),
    ("NHL", 5, 0,   "SO"),
])
def test_prop_card_game_clock_for_every_prop_sport(sport, period, clock, expected):
    """The clock under a live prop badge. NHL and NFL showed nothing."""
    node = _shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = open(_JS_PATH, encoding="utf-8").read()
    fn = _js_func(src, "gameStatusLine")
    ev = {"stateId": "2", "detail": "", "sport": sport, "period": period,
          "clockSec": clock, "isBottom": 0}
    out = _subprocess.run([node, "-e", fn + f"\nconsole.log(gameStatusLine({_json.dumps(ev)}))"],
                          capture_output=True, text=True, timeout=20)
    assert expected in out.stdout, out.stdout + out.stderr


def test_prop_cards_are_refreshed_on_every_poll():
    """Live movement depends on applyPropCards running each tick and on the
    box score being re-fetched until the game is final (only FINAL summaries
    are cached). Pin both, plus a poll interval short enough to feel live."""
    src = open(_JS_PATH, encoding="utf-8").read()
    assert "applyPropCards(allEvents);" in src
    assert "setInterval(refresh, 15000)" in src
    body = src[src.index("function applyPropCards("):]
    assert "if (cached && cached.isFinal)" in body


# ---------------------------------------------------------------------------
# The user's own prop list  (Dec 1 2026)
#   NFL: first td, anytime td, pass td, interceptions, pass yds, rush yds,
#        rec yds, receptions, rush+rec yds
#   NBA: points, threes, rebounds, assists, steals, blocks, double double
#   NHL: goals, first goal, assists, points, saves
# The broker's menu, not Kalshi's, is what the user can place.
# ---------------------------------------------------------------------------
_USER_PROP_MENU = {
    "NFL": {"Touchdowns Over", "Passing TDs Over", "Interceptions Over",
            "Passing Yards Over", "Rushing Yards Over", "Receiving Yards Over",
            "Receptions Over", "Rush + Rec Yards Over"},
    "NBA": {"Points Over", "Threes Over", "Rebounds Over", "Assists Over",
            "Steals Over", "Blocks Over", "Double Double"},
    "NHL": {"Goals Over", "Assists Over", "Points Over", "Saves Over"},
}


@pytest.mark.parametrize("sport", sorted(_USER_PROP_MENU))
def test_selector_offers_exactly_the_users_menu(sport):
    """Nothing the user cannot place, nothing missing. (Blocks was briefly
    removed on a misread of the menu; the user corrected it the same day.)"""
    assert set(PROP_SERIES[sport]) == _USER_PROP_MENU[sport]


def test_first_scorer_markets_are_a_recorded_omission():
    from src.data.kalshi_props import NOT_PRICEABLE_BY_HIT_RATE
    assert "KXNFLFIRSTTD" in NOT_PRICEABLE_BY_HIT_RATE["NFL"]
    assert "KXNHLFIRSTGOAL" in NOT_PRICEABLE_BY_HIT_RATE["NHL"]


@pytest.mark.parametrize("vals,expected", [
    ({"points": 22, "rebounds": 11, "assists": 3, "steals": 1, "blocks": 0}, 2.0),
    ({"points": 30, "rebounds": 9,  "assists": 9, "steals": 1, "blocks": 0}, 1.0),
    ({"points": 12, "rebounds": 10, "assists": 10, "steals": 0, "blocks": 1}, 3.0),
    ({"points": 12}, None),     # incomplete row: no guess
])
def test_double_double_is_a_count_graded_at_rung_two(vals, expected):
    from src.data.player_logs import _dd_categories
    assert _dd_categories(vals) == expected


def test_double_double_bare_name_contract_maps_to_rung_two():
    from src.data.kalshi_props import BINARY_RUNGS, _parse_subtitle
    assert _parse_subtitle("Brice Sensabaugh") is None      # no rung in text
    assert BINARY_RUNGS["KXNBA2D"] == 2.0


def test_double_double_card_reads_naturally():
    html = _render_prop_card(_hit_rate_prop(prop_type="Double Double",
                                            market_line=2.0, hit_count=12,
                                            games_played=20))
    assert "Yes double-double" in html
    assert "Double-double in 12 of 20 games" in html
    assert "2+ double double" not in html


def test_new_props_settle():
    from src.data.prop_outcomes import NBA_STAT_KEY, NFL_STAT_KEY, NHL_STAT_KEY
    assert "Double Double" in NBA_STAT_KEY
    assert NHL_STAT_KEY["Saves Over"] == "saves"
    assert NFL_STAT_KEY["Rush + Rec Yards Over"] == ("rushingYards", "receivingYards")
    assert "Interceptions Over" in NFL_STAT_KEY


# ---------------------------------------------------------------------------
# Analytics tab, live  (Dec 1 2026)
#
# The user asked that the props tiles/data/charts update the moment a prop
# goes final. "Props vs Market" was server-rendered only; the accuracy table
# merged NBA and NHL "Points Over" into one row; NHL/NFL had no league tile to
# update. Tested by running the shipped updaters on a DOM in node.
# ---------------------------------------------------------------------------
_ANALYTICS_FIXTURE = """
<div class="card" id="prop-market-card" data-min-n="50" data-hist-n="10" data-hist-wins="6" data-hist-sum-price="6.5">
  <div id="pm-empty"></div>
  <div id="pm-body" style="display:none;">
    <span id="pm-n"></span><span id="pm-min-n"></span><div id="pm-win-rate"></div>
    <div id="pm-mean-price"></div><div class="stat-value" id="pm-edge"></div><span id="pm-z"></span>
    <span id="pm-not-verdict"></span>
    <table><tbody id="pm-sport-rows">
      <tr data-pm-sport="NBA" data-hist-n="10" data-hist-wins="6" data-hist-sum-price="6.5"><td>NBA</td><td></td><td></td><td></td><td></td></tr>
    </tbody></table>
  </div>
</div>
<span id="pm-collecting"></span><span id="pm-live-badge" style="display:none;"></span>
<div class="card" id="prop-accuracy-card" data-hist-total="10" data-hist-hits="6" data-hist-sum-err="0">
  <div id="pa-total"></div><div id="pa-hit-rate"></div><div id="pa-avg-err"></div>
  <table><tbody>
    <tr data-sport-header="NBA"><td>NBA</td></tr>
    <tr data-sport="NBA" data-prop-type="Points Over" data-type-total="10" data-type-hits="6"><td>Points</td><td>10</td><td>60%</td></tr>
  </tbody></table>
  <div id="pa-by-league"><div id="pa-sport-tiles">
    <div id="pa-sport-NBA" data-sport="NBA" data-hist-sport-total="10" data-hist-sport-hits="6">
      <div class="sport-hit-rate"></div><div class="sport-count"></div></div>
  </div></div>
</div>
<div class="card prop-card" data-sport="NBA" data-prop-type="Points Over" data-confidence="HIGH" data-model-line="22" data-prop-result="HIT" data-prop-actual="25" data-prop-price="0.70"></div>
<div class="card prop-card" data-sport="NHL" data-prop-type="Points Over" data-confidence="HIGH" data-model-line="1" data-prop-result="MISS" data-prop-actual="0" data-prop-price="0.60"></div>
<div class="card prop-card" data-sport="NBA" data-prop-type="Rebounds Over" data-confidence="HIGH" data-model-line="9" data-prop-price="0.70"></div>
<div class="card prop-card" data-sport="NHL" data-prop-type="Goals Over" data-confidence="HIGH" data-model-line="1" data-prop-result="DNP" data-prop-price="0.60"></div>
"""


def _dom_json(html):
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(s):
            super().__init__(convert_charrefs=True)
            s.root = {"tag": "root", "attrs": {}, "kids": []}
            s.stack = [s.root]

        def handle_starttag(s, t, at):
            n = {"tag": t, "attrs": {k: (v or "") for k, v in at}, "kids": []}
            s.stack[-1]["kids"].append(n)
            s.stack.append(n)

        def handle_endtag(s, t):
            for i in range(len(s.stack) - 1, 0, -1):
                if s.stack[i]["tag"] == t:
                    del s.stack[i:]
                    break

        def handle_data(s, d):
            if d.strip():
                s.stack[-1]["kids"].append({"text": d})

    p = P()
    p.feed(html)
    return p.root


def _run_analytics(tmp_path, body):
    node = _shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = open(_JS_PATH, encoding="utf-8").read()
    consts = _re.search(r"var _SVG_W = [^;]+;", src).group(0)
    parts = ['var TODAY_DATE="2026-12-01";', consts,
             _re.search(r"var _PLOT_W = [^;]+;", src).group(0),
             _re.search(r"var _PLOT_H = [^;]+;", src).group(0)]
    for fn in ("updatePropMarket", "updatePropAccuracy", "_updatePaCard", "updateAltPerf",
               "updatePropHitRateChart", "updateAltHitRateChart", "drawHitRateChart",
               "_sx", "_sy", "_pts"):
        parts.append(_js_func(src, fn))
    dom = tmp_path / "dom.json"
    dom.write_text(_json.dumps(_dom_json(_ANALYTICS_FIXTURE)))
    script = (f'require({_json.dumps(str(__import__("pathlib").Path("tests/js/minidom.js").resolve()))});\n'
              + "\n".join(parts) + "\n" + body)
    out = _subprocess.run([node, "-e", script], capture_output=True, text=True,
                          timeout=20, env={**__import__("os").environ, "DOM_JSON": str(dom)})
    assert out.returncode == 0, out.stderr
    return _json.loads(out.stdout)


_READ = """
updatePropAccuracy(); updatePropAccuracy();      // twice: must not double count
var $ = function (id) { return document.getElementById(id); };
var rows = {};
__root.querySelectorAll("tr[data-sport]").forEach(function (r) {
  rows[r.getAttribute("data-sport") + "|" + r.getAttribute("data-prop-type")] =
    r.querySelectorAll("td").map(function (t) { return t.textContent; });
});
var pm = {};
$("pm-sport-rows").querySelectorAll("tr").forEach(function (r) {
  pm[r.getAttribute("data-pm-sport")] = r.querySelectorAll("td").map(function (t) { return t.textContent; });
});
console.log(JSON.stringify({
  n: $("pm-n").textContent, win: $("pm-win-rate").textContent, mp: $("pm-mean-price").textContent,
  edge: $("pm-edge").textContent, body: $("pm-body").style.display, empty: $("pm-empty").style.display,
  badge: $("pm-live-badge").style.display, total: $("pa-total").textContent,
  rows: rows, pm: pm,
  nhl_tile: $("pa-sport-NHL") ? $("pa-sport-NHL").querySelector(".sport-count").textContent : null
}));
"""


def test_props_vs_market_updates_live_and_never_double_counts(tmp_path):
    r = _run_analytics(tmp_path, _READ)
    # 10 in history (6 wins, 6.5 summed price) + today's two priced finals.
    assert r["n"] == "12"
    assert r["win"] == "58.3%"                     # 7 / 12
    assert r["mp"] == "65.0%"                      # (6.5 + 0.7 + 0.6) / 12
    assert r["body"] == "" and r["empty"] == "none" and r["badge"] == ""
    assert r["pm"]["NBA"][1] == "11"
    assert r["pm"]["NHL"][1] == "1"               # league row created on the fly


def test_accuracy_rows_are_per_league_not_per_prop_name(tmp_path):
    r = _run_analytics(tmp_path, _READ)
    assert r["rows"]["NBA|Points Over"][1] == "11"  # only the NBA result
    assert r["rows"]["NHL|Points Over"][1] == "1"   # NHL got its own row
    assert r["total"] == "12"                       # DNP and unsettled excluded


def test_a_league_with_no_history_gets_a_live_tile(tmp_path):
    r = _run_analytics(tmp_path, _READ)
    assert r["nhl_tile"] == "0H / 1M (1 settled)"


class TestUserPropRules:
    """Dec 2 2026 user rules: $25 must win >= $4, and the broker's lowest
    NBA rebounds rung is 4+ (Kalshi lists 2+, which cannot be placed)."""

    def test_fees_match_the_real_fill(self):
        """User's Robinhood Gold fill, Dec 3 2026: 30 @ $0.82, fees $0.32,
        notional $24.60 (Kyren Williams 20+ rushing yards)."""
        from src.models.prop_hit_rate import order_fees, prop_profit
        assert order_fees(30, 0.82) == 0.32
        assert prop_profit(0.82) == round(30 - 24.60 - 0.32, 2)   # $5.08

    def test_profit_math_whole_contracts(self):
        from src.models.prop_hit_rate import prop_profit
        assert prop_profit(0.85) == 4.08    # 29 contracts, $24.92 all-in
        assert prop_profit(0.86) == 3.68    # 29 would cost $25.19 -> 28
        # a flat per-contract fee is still available for what-ifs
        assert prop_profit(0.85, commission=0.02) == 3.64

    def test_cap_sits_at_85c(self):
        from src.models.prop_hit_rate import meets_profit_target
        assert meets_profit_target(0.84)
        assert meets_profit_target(0.85)
        assert not meets_profit_target(0.86)
        assert not meets_profit_target(0.93)

    def test_selector_applies_the_profit_gate(self):
        import inspect
        from src.models import prop_hit_rate
        src = inspect.getsource(prop_hit_rate.select_props)
        assert "meets_profit_target(price)" in src

    def test_nba_rebounds_floor_is_4(self):
        from src.data.kalshi_props import BROKER_MIN_RUNG, PROP_SERIES
        ticker = PROP_SERIES["NBA"]["Rebounds Over"][0]
        assert BROKER_MIN_RUNG[ticker] == 4.0

    def test_ladder_applies_the_floor(self):
        import inspect
        from src.data import kalshi_props as kp
        src = inspect.getsource(kp.fetch_prop_ladder)
        assert "BROKER_MIN_RUNG.get(ticker" in src


class TestCardMatchup:
    """Dec 2 2026: the card shows the Option B flag and the Option A adjusted
    chance — information only, the pick is unchanged."""

    _MU = {"flag": "tough", "flag_score": -3,
           "flag_reasons": ["second night of a back-to-back",
                            "opponent holds threes to -9%"],
           "adj_model_prob": 0.793, "adj_multiplier": 0.8018,
           "adj_parts": {"opp": 0.911, "pace": 0.958, "role": 0.919},
           "adj_h": 15.86, "adj_n": 20}

    def test_flag_and_adjusted_chance_render(self):
        html = _render_prop_card(_hit_rate_prop(matchup=self._MU))
        assert "🔴 Tough matchup" in html
        assert 'data-matchup-flag="tough"' in html
        assert "Matchup-adjusted <b" in html and ">79%</b> (vs 80%)" in html
        assert "second night of a back-to-back; opponent holds threes to -9%" in html
        assert "opponent ×0.91 · pace ×0.96 · minutes ×0.92" in html
        assert "does not pick props yet" in html

    def test_equal_adjusted_chance_shows_no_comparison(self):
        mu = dict(self._MU, flag="favourable", adj_model_prob=0.80, flag_reasons=[])
        html = _render_prop_card(_hit_rate_prop(matchup=mu))
        assert "🟢 Good matchup" in html
        assert "(vs 80%)" not in html
        assert "nothing stands out" in html
        # 78.4% vs 77.8% both display as 78%: no "(vs 78%)" next to "78%"
        html = _render_prop_card(_hit_rate_prop(model_prob=0.7778,
                                                matchup=dict(mu, adj_model_prob=0.7837)))
        assert "(vs 78%)" not in html

    def test_card_without_matchup_is_unchanged(self):
        for p in (_hit_rate_prop(), _hit_rate_prop(matchup={})):
            html = _render_prop_card(p)
            assert "prop-matchup" not in html and "Matchup:" not in html

    def test_matchup_survives_the_state_round_trip(self):
        import inspect
        from src.state import manager
        assert '"matchup":' in inspect.getsource(manager.prop_to_dict)
        assert '"matchup",' in inspect.getsource(manager.merge_picks)


class TestCardMargin:
    """Dec 2 2026: margin over the line — how much room the record's wins had
    (Kessler 10+ pts: 19/20, but 6 wins landed exactly on 10)."""

    def test_margin_math_yes_and_no(self):
        from src.models.prop_matchup import _margin_of, _margins
        assert _margin_of(10, 10.0, "yes") == 0      # exactly on the line
        assert _margin_of(9, 10.0, "yes") == -1      # loss
        assert _margin_of(2, 3.0, "no") == 0         # "under 3": 2 is on the line
        assert _margin_of(3, 3.0, "no") == -1
        games = [{"vals": {"points": v}} for v in (10, 11, 10, 10, 15, 10, 14, 26)]
        m = _margins(games, "points", 10.0, "yes")
        assert m["margin_median_last5"] == 0
        assert m["on_line_wins"] == 4 and m["wins_n"] == 8
        assert m["last10_vals"][:3] == [10, 11, 10]

    def test_margin_renders_on_card(self):
        mu = dict(TestCardMatchup._MU, margin_median=2.5, margin_median_last5=0,
                  on_line_wins=6, wins_n=19, last10_vals=[10, 11, 10])
        html = _render_prop_card(_hit_rate_prop(matchup=mu))
        assert "Margin over the line: median" in html and "+2.5" in html
        assert "right on the line in 6 of 19 wins" in html
        assert "newest first: 10, 11, 10" in html

    def test_no_margin_without_data(self):
        html = _render_prop_card(_hit_rate_prop(matchup=TestCardMatchup._MU))
        assert "Margin over the line" not in html


def test_margin_hidden_for_under_one():
    """'No 1+ goals' can only win at 0 — every win is on the line by construction."""
    mu = dict(TestCardMatchup._MU, margin_median=0, margin_median_last5=0,
              on_line_wins=21, wins_n=21, last10_vals=[0, 0, 1])
    html = _render_prop_card(_hit_rate_prop(side="No", market_line=1.0, matchup=mu))
    assert "Margin over the line" not in html


class TestAccentedNames:
    """Dec 2 2026: Kalshi writes 'Luka Dončić', ESPN 'Luka Doncic'. Keyed on
    .lower() alone, every accented player was silently dropped from props."""

    def test_name_key_folds_accents(self):
        from src.data.player_logs import name_key
        assert name_key("Luka Dončić") == name_key("Luka Doncic") == "luka doncic"
        assert name_key("Nikola Jokić") == "nikola jokic"
        assert name_key("Egor Dëmin") == "egor demin"
        assert name_key("  Juraj  Slafkovský ") == "juraj slafkovsky"

    def test_grader_matches_accented_names(self):
        from src.data.prop_outcomes import _name_match
        assert _name_match("Luka Doncic", "Luka Dončić")

    def test_no_raw_lower_name_lookups_left(self):
        import inspect
        from src.models import prop_hit_rate, prop_matchup
        for mod in (prop_hit_rate, prop_matchup):
            src = inspect.getsource(mod)
            assert '["player"]).strip().lower()' not in src
            assert "pick.player).strip().lower()" not in src


class TestTeamScoring:
    """Dec 3 2026: tonight's expected team score vs his usual, display only.
    NHL/MLB spreads are a fixed ±1.5, so their split comes from the win price."""

    def _games(self, team_score, n=10):
        return [{"vals": {"points": 20}, "team_score": team_score, "opp_score": 100,
                 "season_idx": 1} for _ in range(n)]

    def test_nhl_split_uses_win_price_not_puck_line(self):
        from src.models.prop_matchup import _team_lines
        game = {"spread": {"home_spread": -1.5}, "total": {"line": 6.5},
                "moneyline": {"home_prob": 0.525, "away_prob": 0.475}}
        f = _team_lines(game, True, "NHL")
        # the puck line would say (6.5 + 1.5) / 2 = 4.0 — a coin flip is ~3.3
        assert 3.2 < f["team_implied_total"] < 3.4
        assert f["team_implied_method"] == "win_prob"

    def test_nba_split_uses_spread(self):
        from src.models.prop_matchup import _team_lines
        game = {"spread": {"home_spread": -10.5}, "total": {"line": 231.5},
                "moneyline": {"home_prob": 0.8}}
        assert _team_lines(game, True, "NBA")["team_implied_total"] == 121.0
        assert _team_lines(game, False, "NBA")["team_implied_total"] == 110.5

    def _feat(self, sport, stat, position=None, team_score=115):
        from src.models.prop_matchup import candidate_features
        class L: pass
        log = L(); log.games = self._games(team_score)
        game = {"spread": {"home_spread": -10.5}, "total": {"line": 231.5},
                "moneyline": {"home_prob": 0.8, "away_prob": 0.2}}
        row = {"stat": stat, "threshold": 10, "side": "yes", "player": "X"}
        return candidate_features(sport, log, row, game, True, "1", "A", "B",
                                  "2026-12-03", {}, position=position)

    def test_ratio_and_applicability(self):
        f = self._feat("NBA", "points")
        assert f["team_scoring_expected"] == 121.0 and f["team_scoring_usual"] == 115
        assert abs(f["team_scoring_ratio"] - 121 / 115) < 1e-3
        assert f["team_scoring_applies"] is True
        assert self._feat("NBA", "rebounds")["team_scoring_applies"] is False
        assert self._feat("NHL", "saves")["team_scoring_applies"] is False
        assert self._feat("NFL", "rushing_yards", position="QB")["team_scoring_applies"] is False
        assert self._feat("NFL", "rushing_yards", position="RB")["team_scoring_applies"] is True
        assert self._feat("NFL", "touchdowns", position="WR")["team_scoring_applies"] is True

    def test_card_row_colours_by_side(self):
        mu = dict(TestCardMatchup._MU, team_scoring_applies=True,
                  team_scoring_expected=121.0, team_scoring_usual=115.0,
                  team_scoring_ratio=121 / 115)
        yes = _render_prop_card(_hit_rate_prop(matchup=mu))
        assert "Team scoring:" in yes and "expected <b" in yes and "(+5%)" in yes
        assert "var(--green)\">(+5%)" in yes
        no = _render_prop_card(_hit_rate_prop(side="No", matchup=mu))
        assert "var(--red)\">(+5%)" in no

    def test_card_row_hidden_when_not_applicable(self):
        mu = dict(TestCardMatchup._MU, team_scoring_applies=False,
                  team_scoring_expected=121.0, team_scoring_usual=115.0,
                  team_scoring_ratio=1.05)
        assert "Team scoring:" not in _render_prop_card(_hit_rate_prop(matchup=mu))


class TestTradedPlayerContext:
    """Dec 3 2026: after a trade (Jalen Green PHX -> NO) the 'usual' team
    scoring and pace use only games with his CURRENT team (>= 5), else all
    games flagged 'includes_old_team'. His own record is never split."""

    def _log(self, old_n, new_n):
        class L: pass
        g = ([{"vals": {"points": 20}, "team_score": 120, "opp_score": 110,
               "season_idx": 1, "team_id": "3"} for _ in range(new_n)] +
             [{"vals": {"points": 20}, "team_score": 108, "opp_score": 110,
               "season_idx": 1, "team_id": "21"} for _ in range(old_n)])
        log = L(); log.games = g
        return log

    def _feat(self, log, team_id="3"):
        from src.models.prop_matchup import candidate_features
        game = {"spread": {"home_spread": -4.5}, "total": {"line": 230.5},
                "moneyline": {"home_prob": 0.65, "away_prob": 0.35}}
        row = {"stat": "points", "threshold": 10, "side": "yes", "player": "X"}
        return candidate_features("NBA", log, row, game, True, "1", "A", "B",
                                  "2026-12-03", {}, team_id=team_id)

    def test_uses_current_team_once_enough_games(self):
        f = self._feat(self._log(old_n=15, new_n=6))
        assert f["traded"] and f["team_context"] == "current_team"
        assert f["team_scoring_usual"] == 120          # Pelicans games only
        assert f["past_game_total_avg"] == 230

    def test_falls_back_and_flags_with_few_new_games(self):
        f = self._feat(self._log(old_n=15, new_n=2))
        assert f["team_context"] == "includes_old_team" and f["games_with_team"] == 2
        assert 108 < f["team_scoring_usual"] < 120

    def test_untraded_player_unchanged(self):
        f = self._feat(self._log(old_n=0, new_n=10))
        assert "traded" not in f and f["team_scoring_usual"] == 120

    def test_card_says_with_them_or_flags_old_team(self):
        base = dict(TestCardMatchup._MU, team_scoring_applies=True,
                    team_scoring_expected=117.5, team_scoring_usual=120.0,
                    team_scoring_ratio=117.5 / 120)
        html = _render_prop_card(_hit_rate_prop(matchup=dict(base, team_context="current_team")))
        assert "in his games with them" in html
        html = _render_prop_card(_hit_rate_prop(matchup=dict(
            base, team_context="includes_old_team", games_with_team=1)))
        assert "traded: includes old team (1 game with them)" in html


def _run_js_fns(fns, body):
    node = _shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = open(_JS_PATH, encoding="utf-8").read()
    parts = ['var _REG = { NBA: [4, 720], NFL: [4, 900], NHL: [3, 1200] };']
    parts += [_js_func(src, f) for f in fns]
    out = _subprocess.run([node, "-e", "\n".join(parts) + "\n" + body],
                          capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return _json.loads(out.stdout)


class TestImaginedMissThins:
    """Dec 3 2026: Ovechkin No-goal, 10/10 games without one, sat flat all game."""
    FNS = ("gameFracRemaining", "_binomAtLeast", "propLiveChance", "propLiveAnchored")

    def test_no_side_never_close_still_climbs(self):
        body = ("var v=Array(10).fill(0);"
                "console.log(JSON.stringify([propLiveChance(0,1,'No',v,1),"
                "propLiveChance(0,1,'No',v,0.33), propLiveChance(0,1,'No',v,0.05),"
                "propLiveAnchored(0,1,'No',v,0.33,0.83)]))")
        r = _run_js_fns(self.FNS, body)
        assert abs(r[0] - 10 / 11) < 1e-9          # tip-off unchanged
        assert r[0] < r[1] < r[2] < 1              # rises as time runs out
        assert r[3] > 0.83                         # anchored one rises too

    def test_yes_side_tipoff_unchanged(self):
        body = ("var v=[14,12,9,15,11,8,13,16,10,12];"
                "console.log(JSON.stringify(propLiveChance(0,10,'Yes',v,1)))")
        assert abs(_run_js_fns(self.FNS, body) - 8 / 11) < 1e-9


class TestLiveChanceAnchored:
    """Dec 3 2026: live chance starts at the Kalshi price paid, moves with the replay."""
    FNS = ("gameFracRemaining", "_binomAtLeast", "propLiveChance", "propLiveAnchored")

    def test_tipoff_equals_price_and_moves_with_game(self):
        body = ("var v=[14,12,9,15,11,8,13,16,10,12];"
                "console.log(JSON.stringify([propLiveAnchored(0,10,'Yes',v,1,0.82),"
                "propLiveAnchored(2,10,'Yes',v,0.4,0.82), propLiveAnchored(9,10,'Yes',v,0.6,0.82),"
                "propLiveAnchored(10,10,'Yes',v,0.5,0.82), propLiveAnchored(0,10,'Yes',v,1,null),"
                "propLiveChance(0,10,'Yes',v,1)]))")
        r = _run_js_fns(self.FNS, body)
        assert abs(r[0] - 0.82) < 1e-9          # tip-off = the price
        assert r[1] < 0.82 < r[2] < 1            # behind pace drops, ahead rises
        assert r[3] == 1                         # cleared = decided
        assert abs(r[4] - r[5]) < 1e-9           # no price -> raw replay


class TestLiveChance:
    """Dec 3 2026: in-game chance from his record replayed on the time left."""
    FNS = ("gameFracRemaining", "_binomAtLeast", "propLiveChance")

    def test_tipoff_equals_the_card_estimate(self):
        # 20 games all >= 10, rung 10, nothing yet, whole game left -> 20/21
        r = _run_js_fns(self.FNS, "console.log(JSON.stringify(propLiveChance("
                        "0, 10, 'Yes', Array(20).fill(14), 1)))")
        assert abs(r - 20 / 21) < 1e-9
        # No side: 15 of 16 under 2 -> 15/17 at tip
        vals = "[0,0,0,1,0,1,0,0,0,1,0,0,0,0,0,3]"
        r = _run_js_fns(self.FNS, f"console.log(JSON.stringify(propLiveChance(0, 2, 'No', {vals}, 1)))")
        assert abs(r - 15 / 17) < 1e-9

    def test_progress_moves_it(self):
        body = ("var v=Array(20).fill(14);"
                "console.log(JSON.stringify([propLiveChance(8,10,'Yes',v,0.5),"
                "propLiveChance(2,10,'Yes',v,0.25), propLiveChance(10,10,'Yes',v,0.5),"
                "propLiveChance(2,2,'No',[0,1,0],0.5)]))")
        ahead, behind, done, lost = _run_js_fns(self.FNS, body)
        assert ahead > 0.85 and behind < 0.2 and done == 1 and lost == 0

    def test_game_fraction(self):
        body = ("console.log(JSON.stringify(["
                "gameFracRemaining({sport:'NBA',stateId:'2',period:2,clockSec:0}),"
                "gameFracRemaining({sport:'NHL',stateId:'2',period:3,clockSec:600}),"
                "gameFracRemaining({sport:'NFL',stateId:'1',period:1,clockSec:900})]))")
        half, sixth, pre = _run_js_fns(self.FNS, body)
        assert half == 0.5 and abs(sixth - 1 / 6) < 1e-9 and pre is None


class TestBreakLabels:
    def _line(self, sport, detail, period=2, clock=0):
        body = ("console.log(JSON.stringify(gameStatusLine({sport:'%s',stateId:'2',"
                "detail:'%s',period:%d,clockSec:%d,isBottom:0})))" % (sport, detail, period, clock))
        return _run_js_fns(("gameStatusLine",), body)

    def test_halftime_and_period_ends(self):
        assert ">Halftime<" in self._line("NBA", "Halftime")
        assert ">Halftime<" in self._line("NFL", "Halftime")
        assert ">End of Q1<" in self._line("NBA", "End of 1st Quarter", 1)
        assert ">End of P2<" in self._line("NHL", "End of 2nd Period", 2)
        assert ">Mid 5th<" in self._line("MLB", "Mid 5th", 5)

    def test_running_clock_unchanged(self):
        assert ">Q3 5:12<" in self._line("NBA", "5:12 - 3rd Quarter", 3, 312)


class TestJerseyNumber:
    """Dec 4 2026: '#23' after the player's name, from the ESPN roster."""

    def test_roster_jersey_reaches_the_card_dict(self, monkeypatch):
        from src.data import player_logs
        from src.models.props_analyzer import PropPick
        from src.state.manager import prop_to_dict
        player_logs.clear_caches()
        monkeypatch.setattr(player_logs, "_get_json", lambda url, *a, **k: {"athletes": [
            {"position": "Forwards", "items": [
                {"id": "1966", "fullName": "LeBron James", "jersey": "23",
                 "position": {"abbreviation": "F"}}]}]})
        player_logs.roster("NBA", "13")
        assert player_logs.jersey("NBA", "1966") == "23"
        assert player_logs.jersey("NBA", "999") is None
        assert player_logs.position("NBA", "1966") == "F"
        pk = PropPick(sport="NBA", player="LeBron James", team="x", opponent="y",
                      prop_type="Points Over", model_line=0, market_line=25,
                      market_prob=0.5, model_prob=0.6, edge=0.1, odds_display="",
                      book="kalshi", confidence="HIGH", note="", jersey="23",
                      position="F")
        assert prop_to_dict(pk)["jersey"] == "23"
        assert prop_to_dict(pk)["position"] == "F"

    def test_template_shows_it_only_when_known(self):
        src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
        assert '{% if prop.jersey %}#{{ prop.jersey }}{% endif %}' in src
        assert "{% if prop.jersey and prop.position %}•{% endif %}{{ prop.position or '' }}" in src

    def test_renders_jersey_dot_position(self):
        from jinja2 import Template
        t = Template('{% if prop.jersey or prop.position %}<span class="prop-jersey">{% if prop.jersey %}#{{ prop.jersey }}{% endif %}{% if prop.jersey and prop.position %}•{% endif %}{{ prop.position or \'\' }}</span>{% endif %}')
        assert t.render(prop={"jersey": "9", "position": "G"}).endswith(">#9•G</span>")
        assert t.render(prop={"jersey": "9", "position": None}).endswith(">#9</span>")
        assert t.render(prop={"jersey": None, "position": None}) == ""


class TestPropDetailLine:
    """Dec 4 2026: '4/7 FG · 1/3 3PT' style supporting stats on live prop cards."""
    FNS = ("stripAccents", "propNameKey", "propTranslit", "propResolveName",
           "propBoxTarget", "_pdMadeAtt", "_pdNum", "propBoxRaw", "propDetailLine")

    def _run(self, box, sport, prop):
        src = open(_JS_PATH, encoding="utf-8").read()
        i = src.index("var PROP_NAME_SUFFIX")
        pre = src[i:src.index(";", i) + 1]
        a = src.index("  var _PD = {"); b = src.index("  // Raw box-score string")
        body = (pre + "\n" + "\n".join(_js_func(src, f) for f in self.FNS) + "\n" +
                src[a:b] + f"\nconsole.log(JSON.stringify(propDetailLine({_json.dumps(box)}, "
                f"'Some Player', '{sport}', '{prop}')))")
        out = _subprocess.run([_shutil.which("node") or "node", "-e", body],
                              capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr
        return _json.loads(out.stdout)

    def test_nba_points_and_nfl_receptions(self):
        if not _shutil.which("node"):
            pytest.skip("node not installed")
        nba = {"boxscore": {"players": [{"statistics": [{"keys": [
            "minutes", "points", "fieldGoalsMade-fieldGoalsAttempted",
            "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
            "freeThrowsMade-freeThrowsAttempted", "fouls"],
            "athletes": [{"athlete": {"displayName": "Some Player"},
                          "stats": ["22", "12", "4-7", "1-3", "3-4", "1"]}]}]}]}}
        assert self._run(nba, "NBA", "Points Over") == "4/7 FG · 1/3 3PT · 3/4 FT · 22 min · 1 foul"
        nfl = {"boxscore": {"players": [{"statistics": [{"name": "receiving", "keys": [
            "receptions", "receivingYards", "yardsPerReception", "receivingTouchdowns",
            "longReception", "receivingTargets"],
            "athletes": [{"athlete": {"displayName": "Some Player"},
                          "stats": ["4", "52", "13.0", "0", "21", "6"]}]}]}]}}
        assert self._run(nfl, "NFL", "Receptions Over") == "4/6 catches/targets · 52 rec yds · long 21"
        assert self._run(nfl, "NFL", "Unknown Over") == ""


class TestInjuryOnCard:
    """Dec 5 2026: injury report + in-game injuries shown on prop cards."""

    def test_live_injury_during_game(self):
        if not _shutil.which("node"):
            pytest.skip("node not installed")
        src = open(_JS_PATH, encoding="utf-8").read()
        i = src.index("var PROP_NAME_SUFFIX")
        pre = src[i:src.index(";", i) + 1]
        fns = ("stripAccents", "propNameKey", "propTranslit", "propResolveName", "propLiveInjury")
        summ = {"injuries": [{"injuries": [
            {"status": "Day-To-Day", "date": "2026-12-06T02:16Z", "athlete": {"displayName": "Paul Reed"},
             "details": {"type": "Ankle", "side": "Right"}},
            {"status": "Out", "date": "2026-12-04T22:19Z", "athlete": {"displayName": "Cade Cunningham"},
             "details": {"type": "Knee"}}]}]}
        body = (pre + "\n" + "\n".join(_js_func(src, f) for f in fns) +
                f"\nvar S={_json.dumps(summ)};console.log(JSON.stringify(["
                "propLiveInjury(S,'Paul Reed','2026-12-06T00:30Z'),"
                "propLiveInjury(S,'Cade Cunningham','2026-12-06T00:30Z'),"
                "propLiveInjury(S,'Nobody','2026-12-06T00:30Z')]))")
        out = _subprocess.run(["node", "-e", body], capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr
        assert _json.loads(out.stdout) == [
            "🩹 Hurt during the game: Day-To-Day · right ankle",
            "🩹 Injury report: Out · knee", ""]

    def test_morning_detail_reaches_features(self, monkeypatch):
        from src.models import prop_matchup as pm
        pm._injury_cache.clear(); pm._injury_detail.clear()
        class R:
            def __init__(self, d): self.d = d
            def read(self): return _json.dumps(self.d).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        data = {"injuries": [{"displayName": "Detroit Pistons", "injuries": [
            {"status": "Questionable", "athlete": {"displayName": "Paul Reed"},
             "shortComment": "Reed is questionable with an ankle sprain.",
             "details": {"type": "Ankle", "side": "Right"}},
            {"status": "Out", "athlete": {"displayName": "Cade Cunningham"}, "details": {"type": "Knee"}}]}]}
        monkeypatch.setattr(pm.urllib.request, "urlopen", lambda *a, **k: R(data))
        inj = pm.injuries("NBA")
        assert inj and pm._injury_detail[("NBA", "paul reed")]["type"] == "Ankle"
        src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
        assert "🩹 Injury report:" in src and "Teammates out:" in src


class TestConfidenceLabel:
    """Badge = matchup-adjusted % banded at 92 / 85 (user, Dec 7 2026), falling
    back to h/(n+1). Display only."""

    def test_bands(self):
        from src.models.prop_hit_rate import confidence_label
        assert confidence_label(0.92) == "HIGH"
        assert confidence_label(0.9199) == "MEDIUM"
        assert confidence_label(0.85) == "MEDIUM"
        assert confidence_label(0.8499) == "LOW"

    def test_uses_adjusted_when_present(self):
        from types import SimpleNamespace
        from src.models.prop_hit_rate import _card_confidence
        # Danny Wolf, Dec 7: card 94.1%, adjusted 90.05% -> MEDIUM, not HIGH.
        wolf = SimpleNamespace(model_prob=0.9412, matchup={"adj_model_prob": 0.9005})
        assert _card_confidence(wolf) == "MEDIUM"
        bare = SimpleNamespace(model_prob=0.9412, matchup={})
        assert _card_confidence(bare) == "HIGH"

    def test_saved_dict_and_page(self):
        import inspect
        from src.models.prop_hit_rate import _card_confidence
        from src.report import generator
        assert _card_confidence({"model_prob": 0.9412,
                                 "matchup": {"adj_model_prob": 0.9005}}) == "MEDIUM"
        assert "_card_confidence(_p)" in inspect.getsource(generator)

    def test_selector_sets_it_after_matchup(self):
        import inspect
        from src.models import prop_hit_rate
        src = inspect.getsource(prop_hit_rate.select_props)
        assert src.index("_compute_matchup(") < src.index("_card_confidence(")


class TestMatchupTieBreak:
    """User, Dec 6 2026: record first, then matchup-adjusted %, then growth."""

    def test_adjusted_breaks_equal_records_before_growth(self):
        from src.models.prop_hit_rate import rank_key
        cheap_tough = {"model_prob": 0.9091, "growth": 0.08,
                       "matchup": {"adj_model_prob": 0.82}}
        dear_good = {"model_prob": 0.9091, "growth": 0.02,
                     "matchup": {"adj_model_prob": 0.93}}
        assert rank_key(dear_good) > rank_key(cheap_tough)

    def test_record_still_comes_first(self):
        from src.models.prop_hit_rate import rank_key
        better_record = {"model_prob": 0.92, "growth": 0.01,
                         "matchup": {"adj_model_prob": 0.70}}
        worse_record = {"model_prob": 0.91, "growth": 0.09,
                        "matchup": {"adj_model_prob": 0.95}}
        assert rank_key(better_record) > rank_key(worse_record)

    def test_missing_adjusted_counts_as_neutral(self):
        from src.models.prop_hit_rate import rank_key
        none = {"model_prob": 0.9, "growth": 0.05}
        down = {"model_prob": 0.9, "growth": 0.05, "matchup": {"adj_model_prob": 0.85}}
        up = {"model_prob": 0.9, "growth": 0.05, "matchup": {"adj_model_prob": 0.91}}
        assert rank_key(up) > rank_key(none) > rank_key(down)

    def test_rerun_merge_uses_the_tie_break(self):
        from src.models.prop_hit_rate import rank_key
        from src.state.manager import _prop_beats
        old = {"model_prob": 0.9, "growth": 0.08, "matchup": {"adj_model_prob": 0.82}}
        new = {"model_prob": 0.9, "growth": 0.02, "matchup": {"adj_model_prob": 0.92}}
        assert _prop_beats(rank_key(new), rank_key(old))
        assert not _prop_beats(rank_key(old), rank_key(new))

    def test_selector_computes_matchup_before_choosing(self):
        import inspect
        from src.models import prop_hit_rate
        src = inspect.getsource(prop_hit_rate.select_props)
        assert src.index("_compute_matchup(") < src.index("ranked = sorted(")


class TestYardageChunks:
    """Dec 10 2026: yards arrive by the catch/carry, not one at a time.

    Mack Hollins 10+ receiving yards, halftime, 5 yards on 1 catch: thinning
    yards one by one read 91% while Kalshi traded 65%.
    """
    FNS = ("gameFracRemaining", "_binomAtLeast", "_chunkAtLeast",
           "propLiveChance", "propLiveAnchored")
    V = "[42,32,48,36,53,87,18,51]"
    U = "[5,3,5,3,3,6,2,4]"

    def test_hollins_halftime_drops_and_tipoff_unchanged(self):
        body = (f"var v={self.V},u={self.U};"
                "console.log(JSON.stringify([propLiveAnchored(5,10,'Yes',v,0.5,0.83,u),"
                "propLiveAnchored(5,10,'Yes',v,0.5,0.83),"
                "propLiveAnchored(0,10,'Yes',v,1,0.83,u), propLiveChance(0,10,'Yes',v,1,u)]))")
        r = _run_js_fns(self.FNS, body)
        assert r[1] > 0.9                    # the old yard-by-yard reading
        assert 0.7 < r[0] < 0.85             # by the catch: much lower
        assert abs(r[2] - 0.83) < 1e-9       # kickoff still = price paid
        assert abs(r[3] - 8 / 9) < 1e-9      # and = the card's h/(n+1)

    def test_mismatched_units_fall_back(self):
        body = (f"var v={self.V};"
                "console.log(JSON.stringify([propLiveChance(5,10,'Yes',v,0.5,[1,2]),"
                "propLiveChance(5,10,'Yes',v,0.5)]))")
        r = _run_js_fns(self.FNS, body)
        assert abs(r[0] - r[1]) < 1e-12

    def test_record_units_stamped_for_yardage_only(self):
        from src.models import prop_matchup as pm
        assert pm.YARDAGE_UNITS["receiving_yards"] == "receptions"
        assert pm.YARDAGE_UNITS["rushing_yards"] == "rushing_attempts"
        assert "points" not in pm.YARDAGE_UNITS
        from src.data import player_logs as pl
        for unit in pm.YARDAGE_UNITS.values():
            assert unit in pl.STAT_COLUMNS["NFL"]
