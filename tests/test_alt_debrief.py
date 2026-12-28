"""Dec 15 2026: the card's shown alt lines in the nightly debrief.
Display-and-log only — never in the budget record, P&L or CLV average."""
import inspect
import json

import pytest


@pytest.fixture
def alog(tmp_path, monkeypatch):
    from src.state import alt_log
    monkeypatch.setattr(alt_log, "ALT_LOG_DIR", tmp_path)
    rows = {
        "a": {"sport": "NHL", "market": "Spread", "side": "Edmonton Oilers", "line": 2.5,
              "game": "Edmonton Oilers @ Montreal Canadiens", "ask_at_first": 0.81, "ask": 0.80,
              "model_prob": 0.86, "profit_25": 5.36, "shown": True, "rank": 1, "outcome": "win"},
        "b": {"sport": "NBA", "market": "Total", "side": "Under", "line": 242.5,
              "game": "Minnesota Timberwolves @ Utah Jazz", "ask_at_first": 0.84,
              "model_prob": 0.88, "profit_25": 4.36, "shown": True, "rank": 1, "outcome": "loss"},
        "c": {"sport": "NBA", "market": "Total", "side": "Over", "line": 197.5,
              "game": "X @ Y", "ask_at_first": 0.79, "model_prob": 0.8, "profit_25": 6.14,
              "shown": True, "rank": 2},
        "d": {"sport": "NBA", "market": "Total", "side": "Over", "line": 190.5,
              "game": "X @ Y", "shown": False, "outcome": "win"},
    }
    (tmp_path / "2026-12-14.json").write_text(json.dumps(
        {"schema_version": 1, "date": "2026-12-14", "entries": rows}))
    return tmp_path


def test_alts_for_reads_only_shown_rows_with_results(alog):
    from src.report.debrief_builder import _alts_for
    out = _alts_for("2026-12-14")
    assert [a["label"] for a in out] == ["Under 242.5", "Over 197.5", "Edmonton Oilers +2.5"]
    assert [a["result"] for a in out] == ["LOST", "PENDING", "WON"]
    assert out[0]["stake_line"] == "$25 bet: -$25.00"
    assert out[2]["stake_line"] == "$25 bet: +$5.36"
    assert out[2]["price"] == 0.81          # the morning ask the card showed
    assert out[1]["stake_line"] == ""


def test_render_has_alt_section_grouped_by_sport(alog):
    from src.report.debrief_builder import _alts_for, _render_html
    a = _alts_for("2026-12-14")
    e = {"date": "2026-12-14", "headline": "", "budget_record": "0-0",
         "watchlist_record": "0-0", "budget_pnl": 0, "picks": [], "props": [],
         "alt_lines": a, "alt_lines_record": "1-1", "patterns": [],
         "model_observations": [], "generated_at": "now"}
    html = _render_html(e, "n/a")
    assert "Alt Lines — 1-1" in html and "NBA — 0-1" in html and "NHL — 1-0" in html
    assert "Edmonton Oilers +2.5" in html


def test_alts_never_reach_budget_numbers():
    from src.report import debrief_builder
    src = inspect.getsource(debrief_builder.build)
    for name in ("budget_pnl", "avg_clv", "budget_results"):
        for line in src.splitlines():
            if name in line and "=" in line.split(name, 1)[1][:3]:
                assert "alts_out" not in line and "al_w" not in line


def test_nightly_snapshot_grades_alt_lines():
    from src.data import results_snapshot
    src = inspect.getsource(results_snapshot)
    assert "_alt_log.settle(picks_date + timedelta(days=1), lookback_days=1)" in src
    wf = open(".github/workflows/results_snapshot.yml").read()
    assert "state/alt_log/" in wf


def test_pwa_debrief_renders_alt_lines():
    tpl = open("src/report/templates/report_spa.html").read()
    assert "entry.alt_lines" in tpl and 'data-debrief-alt="1"' in tpl


def test_alt_win_rate_trend_chart_is_built_per_period():
    """Dec 26 2026 (user): Alt Lines Performance gets the props' Win Rate Trend
    chart. Same maths as the props chart; fewer than 3 graded = no chart."""
    from src.data.outcome_checker import hit_rate_chart
    rows = [{"date": f"2026-12-{d:02d}", "hit": d % 3 != 0} for d in range(7, 20)]
    c = hit_rate_chart(rows)
    assert c["has_data"] and c["total"] == len(rows)
    assert c["x_labels"][0]["val"] == "12-07" and c["x_labels"][-1]["val"] == "12-19"
    assert len(c["wr_points"].split()) == len(rows) - 2
    assert not hit_rate_chart(rows[:2])["has_data"]


def test_alt_chart_markup_and_live_hook():
    src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
    js = open("src/report/templates/_report_js.html", encoding="utf-8").read()
    assert 'id="svg-alt-hr{{ sfx }}"' in src and 'id="alt-hist-data{{ sfx }}"' in src
    assert 'data-alt-sfx="{{ sfx }}"' in src
    assert "function updateAltHitRateChart" in js
    # the live alt updater redraws the chart after today's results land
    body = js[js.index("function updateAltPerf"):js.index("function initChartScrubs")]
    assert "updateAltHitRateChart(" in body


def test_alt_market_split_by_league_lines_up_across_periods():
    """Dec 27 2026 (user): Spread and Total shown inside each league. A
    league x market seen in any period is listed in every period (zeros)."""
    from src.state.alt_log import performance
    rows = [
        {"date": "2026-12-05", "sport": "NFL", "market": "Total", "price": 0.8, "won": True},
        {"date": "2026-12-20", "sport": "NFL", "market": "Spread", "price": 0.8, "won": False},
        {"date": "2026-12-20", "sport": "NBA", "market": "Total", "price": 0.8, "won": True},
    ]
    since = performance(rows, start="2026-12-09", sports=["NBA", "NFL"], markets=["Spread", "Total"])
    sm = since["by_sport_market"]
    assert set(sm["NFL"]) == {"Spread", "Total"} and sm["NFL"]["Total"]["n"] == 0
    assert set(sm["NBA"]) == {"Total"}          # NBA never had an alt spread
    assert sm["NFL"]["Spread"]["losses"] == 1


def test_alt_market_rows_carry_league_keys_for_the_live_updater():
    src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
    js = open("src/report/templates/_report_js.html", encoding="utf-8").read()
    assert 'data-ap-sm="{{ sm }}"' in src and '"All leagues"' in src
    assert '["sm", "data-ap-sm"]' in js
