"""Alternate lines on the Kalshi ladder (Dec 6 2026, checkpoint alt_lines)."""
from datetime import date

import pytest
from scipy.stats import norm

from src.models import alt_lines as al


def _total_ladder(mu, sd, lines):
    return [{"ticker": f"T{l}", "line": l, "over_prob": round(1 - norm.cdf(l, mu, sd), 4),
             "over_ask": round(1 - norm.cdf(l, mu, sd) + 0.01, 4),
             "under_ask": round(norm.cdf(l, mu, sd) + 0.01, 4)} for l in lines]


def _spread_ladder(mu, sd, spreads):
    out = []
    for hs in spreads:
        p = float(norm.cdf((mu + hs) / sd))
        out.append({"ticker": f"S{hs}", "home_spread": hs, "home_prob": round(p, 4),
                    "home_ask": round(p + 0.01, 4), "away_ask": round(1 - p + 0.01, 4),
                    "home_side": "yes" if hs < 0 else "no"})
    return out


def test_fit_recovers_market_shape():
    mu, sd = al.market_total_shape(_total_ladder(217.0, 17.0, [201.5 + 2 * i for i in range(16)]))
    assert mu == pytest.approx(217.0, abs=0.2) and sd == pytest.approx(17.0, abs=0.3)
    mu, sd = al.market_margin_shape(_spread_ladder(-5.0, 13.0, [x + 0.5 for x in range(-15, 15, 2)]))
    assert mu == pytest.approx(-5.0, abs=0.2) and sd == pytest.approx(13.0, abs=0.3)


def _game(model_total, model_margin):
    return {"home_team": "H", "away_team": "A", "commence_time": "2099-01-01T00:00Z",
            "total": {"line": 217.5}, "spread": {"home_spread": -4.5},
            "total_ladder": _total_ladder(217.0, 17.0, [205.5 + 2 * i for i in range(12)]),
            "spread_ladder": _spread_ladder(4.0, 13.0, [-10.5, -8.5, -6.5, -4.5, -2.5, 2.5]),
            "_decision": {"features": {"expected_total": model_total,
                                       "effective_margin": model_margin}}}


def test_model_equal_to_market_finds_nothing(monkeypatch):
    monkeypatch.setattr(al, "_cap", lambda *a: 0.15)
    rows = al.score_game("NBA", _game(217.0, 4.0))
    assert rows and max(r["model_prob"] - r["mid"] for r in rows) < 0.01


def test_higher_model_total_favours_overs_not_unders(monkeypatch):
    monkeypatch.setattr(al, "_cap", lambda *a: 0.15)
    rows = al.score_game("NBA", _game(225.0, 4.0))
    tot = [r for r in rows if r["market"] == "Total"]
    assert all(r["model_prob"] > r["mid"] for r in tot if r["side"] == "Over")
    assert all(r["model_prob"] < r["mid"] for r in tot if r["side"] == "Under")


def test_spread_orientation_home_and_away(monkeypatch):
    monkeypatch.setattr(al, "_cap", lambda *a: 0.15)
    rows = al.score_game("NHL", _game(217.0, 8.0))     # model likes the home team more
    sp = [r for r in rows if r["market"] == "Spread"]
    home = [r for r in sp if r["side"] == "H"]
    away = [r for r in sp if r["side"] == "A"]
    assert all(r["model_prob"] > r["mid"] for r in home)
    assert all(r["model_prob"] < r["mid"] for r in away)
    # away line is the mirror of the home line
    assert {r["line"] for r in away} == {-r["line"] for r in home}


def test_cap_clamps_tail(monkeypatch):
    monkeypatch.setattr(al, "_cap", lambda *a: 0.05)
    rows = al.score_game("NBA", _game(240.0, 4.0))
    assert all(abs(r["model_prob"] - r["mid"]) <= 0.05 + 1e-9 for r in rows)
    assert any(r["cap_fired"] for r in rows)


def test_select_skips_main_line_and_non_display_markets(monkeypatch):
    monkeypatch.setattr(al, "_cap", lambda *a: 0.15)
    rows = al.score_game("NBA", _game(226.0, 4.0))
    shown = al.select(rows)
    assert shown, "an 9-point model disagreement should surface an alternate"
    assert all(not r["is_main"] for r in shown)
    assert all((r["sport"], r["market"]) in al.ALT_DISPLAY_MARKETS for r in shown)
    # one per game x market x direction
    keys = [(r["game"], r["market"], al._direction(r)) for r in shown]
    assert len(keys) == len(set(keys))
    assert all(r["ask"] >= al.ALT_MIN_PRICE and r["edge"] >= al.ALT_MIN_EDGE for r in shown)


def test_missing_inputs_score_nothing():
    g = _game(220.0, 4.0)
    g["_decision"] = {}
    assert al.score_game("NBA", g) == []
    assert al.score_game("NBA", {"home_team": "H"}) == []


def test_log_roundtrip_and_per_sport_demotion(tmp_path, monkeypatch):
    from src.state import alt_log
    monkeypatch.setattr(alt_log, "ALT_LOG_DIR", tmp_path)
    monkeypatch.setattr(al, "_cap", lambda *a: 0.15)
    d = date(2099, 1, 1)
    nba = al.score_game("NBA", _game(226.0, 4.0)); al.select(nba)
    nhl = al.score_game("NHL", _game(217.0, 8.0))
    for r in nhl:
        r["sport"] = "NHL"
    al.select(nhl)
    alt_log.record(d, nba)
    alt_log.record(d, nhl)
    shown = alt_log.shown_for(d)
    assert {r["sport"] for r in shown} >= {"NBA"}
    first = {r["ticker"]: r["ask_at_first"] for r in shown}
    # Re-run with a moved price: first price kept, NBA untouched by an NHL write.
    for r in nba:
        r["ask"] = (r["ask"] or 0) + 0.02
    alt_log.record(d, nba)
    again = {r["ticker"]: r["ask_at_first"] for r in alt_log.shown_for(d) if r["sport"] == "NBA"}
    assert all(again[t] == first[t] for t in again if t in first)


def test_settle_grades_from_scores(tmp_path, monkeypatch):
    from src.state import alt_log
    import src.data.outcome_checker as oc
    monkeypatch.setattr(alt_log, "ALT_LOG_DIR", tmp_path)
    d = date(2026, 12, 6)
    rows = [{"sport": "NBA", "game": "A @ H", "home_team": "H", "away_team": "A",
             "market": "Total", "side": "Over", "line": 220.5, "ask": 0.4, "mid": 0.39,
             "commence_time": "2026-12-06T00:00Z"},
            {"sport": "NBA", "game": "A @ H", "home_team": "H", "away_team": "A",
             "market": "Spread", "side": "H", "line": -6.5, "ask": 0.4, "mid": 0.39,
             "commence_time": "2026-12-06T00:00Z"}]
    alt_log._save(alt_log._path(d), {"entries": {alt_log._key(d, r): dict(r) for r in rows}})
    monkeypatch.setattr(oc, "_fetch_espn_final_scores", lambda sp, gd: {"x": 1})
    monkeypatch.setattr(oc, "_find_game_score", lambda s, h, a: {"home_score": 115, "away_score": 110})
    assert alt_log.settle(date(2026, 12, 7)) == 2
    got = {e["market"]: e["outcome"] for e in alt_log._load(alt_log._path(d))["entries"].values()}
    assert got == {"Total": "win", "Spread": "loss"}


def test_card_renders():
    import jinja2
    src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
    start = src.index("{% macro alt_card")
    end = src.index("{% endmacro %}", start) + len("{% endmacro %}")
    t = jinja2.Environment().from_string(src[start:end] + "{{ alt_card(a, 'badge-nhl', 'NHL') }}")
    a = {"sport": "NHL", "rank": 1, "market": "Total", "side": "Under", "line": 4.5,
         "game": "CBJ @ TBL", "away_team": "CBJ", "is_main": False, "ask": 0.24, "profit_25": 73.22,
         "model_prob": 0.375, "edge": 0.135, "model_centre": 5.24, "market_centre": 6.06,
         "market_width": 2.33, "cap_fired": True, "home_team": "TBL"}
    html = t.render(a=a)
    assert "Under 4.5" in html and "24¢" in html and "$25 wins $73.22" in html
    a.update(market="Spread", side="Columbus", line=-1.5)
    html = t.render(a=a)
    assert "Columbus -1.5" in html
    assert "Model has TBL by 5.2" in html and "the market has TBL by 6.1" in html
    a.update(model_centre=-0.7, market_centre=0.2)
    html = t.render(a=a)
    assert "Model has CBJ by 0.7" in html and "the market has TBL by 0.2" in html


def test_every_display_sport_stamps_a_centre():
    """alt_lines reads effective_margin / expected_total from the decision-log
    features. MLB stamped neither and CFB used its own name until Dec 6 2026,
    so their ladders could never be priced. Source check, per analyzer."""
    src = open("src/models/edge_finder.py", encoding="utf-8").read()
    mlb = src[src.index("def analyze_mlb_game"):src.index("# NFL Edge Finder")]
    assert '"effective_margin": _lv.get("effective_margin")' in mlb
    assert '"expected_total": _lv.get("blended_total")' in mlb
    cfb = src[src.index("def analyze_cfb_game"):]
    # Priced games carry the centre; the skipped-game stamp must NOT, or the
    # scorer would price a game the model refused.
    priced = cfb[cfb.index("markets_for_log, recs)") - 900:cfb.index("markets_for_log, recs)")]
    assert '"effective_margin": margin' in priced
    skipped = cfb[:cfb.index('"cfb_skipped": reason')+400]
    assert '"effective_margin"' not in skipped[skipped.rindex("_stamp_decision"):]
    for sp, mk in (("NFL", "Spread"), ("NFL", "Total"), ("CFB", "Spread"),
                   ("MLB", "Spread"), ("MLB", "Total")):
        assert (sp, mk) in al.ALT_DISPLAY_MARKETS


def test_cfb_tab_has_alt_section():
    src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
    for sp in ("nba", "mlb", "nhl", "nfl", "cfb"):
        assert f'id="sect-{sp}-alt"' in src, sp


def test_alt_card_is_wired_to_the_live_scoreboard():
    """User, Dec 7 2026: alt cards showed no live score, win probability or
    final WON/LOST. They carry a game card's data attributes so applyCard()
    handles them, and never data-in-budget (no W/L or P&L tallies)."""
    src = open("src/report/templates/report_spa.html").read()
    i = src.index("{% macro alt_card")
    body = src[i:src.index("{% endmacro %}", i)]
    for attr in ("data-home-team=", "data-away-team=", "data-bet-type=", "data-pick=",
                 "data-sport=", "data-commence-time=", "data-market-prob-pct="):
        assert attr in body, attr
    assert 'class="live-status"' in body and "pick-live-pill" in body
    assert "data-in-budget=" not in body
    js = open("src/report/templates/_report_js.html").read()
    assert '.card[data-home-team]' in js          # applyCard's selector covers .alt-card


def test_select_ranks_by_probability_not_growth():
    """User, Dec 8 2026: the alternates most likely to win (props rule), not
    the biggest gap. One per game; the main line never shows."""
    from src.models.alt_lines import select

    def r(game, line, q, ask, growth, main=False):
        return {"sport": "NHL", "market": "Spread", "game": game, "side": "X",
                "line": line, "ask": ask, "edge": q - ask, "model_prob": q,
                "growth": growth, "pays": True, "is_main": main}
    rows = [r("A@B", -2.5, 0.40, 0.25, 0.09),      # long shot, biggest growth
            r("A@B", 1.5, 0.82, 0.78, 0.02),       # most likely -> chosen
            r("A@B", -1.5, 0.60, 0.50, 0.05, main=True),
            r("C@D", 2.5, 0.75, 0.70, 0.03)]
    shown = select(rows)
    assert [(x["game"], x["line"]) for x in shown] == [("A@B", 1.5), ("C@D", 2.5)]
    assert shown[0]["rank"] == 1


def test_select_floor_keeps_long_shots_off_the_card():
    """User, Dec 14 2026: Colorado -2.5 at 26c (model 29%) was the only rung of
    its game to clear 3pp and took a card. Shown rungs need the model >= 70%;
    the 3pp gate stays, and below-floor rows are still logged (not shown)."""
    from src.models.alt_lines import select, ALT_MIN_PROB, ALT_MIN_EDGE
    assert ALT_MIN_PROB == 0.70 and ALT_MIN_EDGE == 0.03

    def r(game, line, q, ask):
        return {"sport": "NHL", "market": "Spread", "game": game, "side": "X",
                "line": line, "ask": ask, "edge": q - ask, "model_prob": q,
                "growth": 0.01, "pays": True, "is_main": False}
    rows = [r("UTA@COL", -2.5, 0.290, 0.26),     # long shot: +3.0pp, 29%
            r("UTA@COL", 1.5, 0.806, 0.78),      # 80.6% but only +2.6pp
            r("BUF@OTT", 1.5, 0.846, 0.81),      # passes both
            r("X@Y", 1.5, 0.695, 0.65)]          # +4.5pp but 69.5%
    shown = select(rows)
    assert [x["game"] for x in shown] == ["BUF@OTT"]
    assert rows[0]["qualifies"] is False and rows[3]["qualifies"] is False
