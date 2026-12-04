"""Dec 2 2026 (user): a late-scratched prop player (Towns, Dec 2) must be a
DNP everywhere — never a miss in the prop charts, accuracy tables, Props vs
Market tile, prop log or debrief."""
import json
from pathlib import Path


def _box(*athletes):
    return {"boxscore": {"players": [{"statistics": [{
        "keys": ["points", "rebounds"], "athletes": list(athletes)}]}]}}


def _a(name, pts=None, reb=None, dnp=False):
    d = {"athlete": {"displayName": name}, "stats": [] if dnp else [str(pts), str(reb)]}
    if dnp:
        d["didNotPlay"] = True
        d["reason"] = "COACH'S DECISION"
    return d


class TestGraderDnp:
    def test_scratched_player_is_dnp_not_zero(self):
        from src.data.prop_outcomes import _get_nba_player_stat, _get_player_stat_sum
        s = _box(_a("Karl-Anthony Towns", dnp=True), _a("Jalen Brunson", 30, 4))
        assert _get_nba_player_stat(s, "Karl-Anthony Towns", "rebounds") is None
        assert _get_player_stat_sum(s, "Karl-Anthony Towns", "rebounds") is None

    def test_scratched_player_never_borrows_a_same_surname_players_line(self):
        # Dec 2 2026, TOR @ SA: Scottie Barnes out, Harrison Barnes in the same box
        from src.data.prop_outcomes import _get_nba_player_stat
        s = _box(_a("Scottie Barnes", dnp=True), _a("Harrison Barnes", 14, 6))
        assert _get_nba_player_stat(s, "Scottie Barnes", "points") is None
        assert _get_nba_player_stat(s, "Harrison Barnes", "points") == 14.0


class TestChartsExcludeDnp:
    def test_rolling_prop_chart_skips_dnp(self, monkeypatch):
        from src.data import outcome_checker as oc
        rows = ([{"date": "2026-11-0%d" % (i + 1), "hit": True} for i in range(4)]
                + [{"date": "2026-11-05", "hit": None, "dnp": True}] * 3)
        monkeypatch.setattr(oc, "_load_prop_history", lambda: rows)
        out = oc.build_prop_chart_data()
        assert out["total"] == 4
        recs = json.loads(out["hist_records_json"])
        assert all(r["hit"] for r in recs)          # no DNP turned into a miss

    def test_accuracy_tables_skip_dnp(self, monkeypatch):
        from src.data import outcome_checker as oc
        rows = [{"date": "2026-11-01", "prop_type": "Rebounds Over", "hit": True,
                 "model_line": 9, "actual_stat": 11, "player": "A"},
                {"date": "2026-11-02", "prop_type": "Rebounds Over", "hit": None, "dnp": True,
                 "model_line": 9, "actual_stat": None, "player": "B"}]
        monkeypatch.setattr(oc, "_load_prop_history", lambda: rows)
        acc = oc.load_prop_accuracy()
        assert json.dumps(acc).count('"misses": 1') == 0

    def test_props_vs_market_tile_counts_only_real_results(self):
        import inspect
        from src.report import generator
        assert 'isinstance(r.get("hit"), bool)' in inspect.getsource(generator)


class TestLiveCardsDnp:
    def test_live_grader_resolves_names_and_skips_scratched(self):
        for f in ("src/report/templates/_report_js.html", "src/report/templates/report.html"):
            t = Path(f).read_text()
            assert "function propBoxTarget" in t and "if (ath[a].didNotPlay) continue;" in t
            # every stat getter resolves first; surname-only matching is gone from them
            assert t.count("var target = propBoxTarget(summary,") >= 4
            assert "propNameMatch(name, playerName)" not in t
            assert "propNameMatch(name, batterName)" not in t


def test_in_box_but_no_row_in_that_stat_group_is_zero_not_dnp():
    """Dec 3 2026, live: ESPN lists an NFL player under 'receiving' only once
    he is targeted. Corum (carries, no catches) must read 0 receptions — an
    'under 4 receptions' WIN — never DNP. Absent from the whole box = DNP."""
    from src.data.prop_outcomes import _get_player_stat_sum
    summary = {"boxscore": {"players": [{"statistics": [
        {"name": "rushing", "keys": ["rushingAttempts", "rushingYards"],
         "athletes": [{"athlete": {"displayName": "Blake Corum"}, "stats": ["6", "22"]}]},
        {"name": "receiving", "keys": ["receptions", "receivingYards"],
         "athletes": [{"athlete": {"displayName": "Kyren Williams"}, "stats": ["1", "1"]}]},
    ]}]}}
    assert _get_player_stat_sum(summary, "Blake Corum", "receptions") == 0.0
    assert _get_player_stat_sum(summary, "Kyren Williams", "rushingYards") == 0.0
    assert _get_player_stat_sum(summary, "Blake Corum", "rushingYards") == 22.0
    assert _get_player_stat_sum(summary, "Konata Mumpfield", "receptions") is None
