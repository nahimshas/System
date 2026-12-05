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


# ── NFL: absent from the box is NOT automatically a DNP (Dec 3 2026) ─────────
# ESPN's NFL box lists a player only once he records something, so a receiver
# with no targets is absent — same as a scratch. He is a real 0 only when both
# teams published the inactive list, he is not on it, and he is on a 53-man
# roster. Anything unclear stays DNP (a void, which is what the broker pays).

def _nfl_summary(inactive=("Ty Simpson",), publish_both=True):
    box = {"boxscore": {"players": [
        {"team": {"id": "14"}, "statistics": [{"name": "receiving", "keys": ["receptions"],
            "athletes": [{"athlete": {"displayName": "Puka Nacua"}, "stats": ["7"]}]}]},
        {"team": {"id": "12"}, "statistics": [{"name": "receiving", "keys": ["receptions"],
            "athletes": [{"athlete": {"displayName": "Travis Kelce"}, "stats": ["5"]}]}]},
    ]}}
    def inj(n):
        return {"status": "Out", "athlete": {"displayName": n},
                "details": {"type": "Coach's Decision",
                            "fantasyStatus": {"abbreviation": "INACTIVE"}}}
    blocks = [{"injuries": [inj(n) for n in inactive]}]
    blocks.append({"injuries": [inj("Harrison Butker")] if publish_both else []})
    box["injuries"] = blocks
    return box


class TestNflActiveZero:
    def _po(self, monkeypatch, roster=("Konata Mumpfield", "Puka Nacua", "Ty Simpson")):
        from src.data import prop_outcomes as po
        po._ROSTER_CACHE.clear()
        monkeypatch.setattr(po, "_active_roster", lambda path, tid: list(roster))
        return po

    def test_active_player_with_nothing_is_zero(self, monkeypatch):
        po = self._po(monkeypatch)
        assert po._dressed_with_zero(_nfl_summary(), "Konata Mumpfield") is True

    def test_inactive_player_stays_dnp(self, monkeypatch):
        po = self._po(monkeypatch)
        assert po._dressed_with_zero(_nfl_summary(), "Ty Simpson") is False

    def test_unpublished_list_stays_dnp(self, monkeypatch):
        po = self._po(monkeypatch)
        s = _nfl_summary(publish_both=False)
        assert po._dressed_with_zero(s, "Konata Mumpfield") is False

    def test_not_on_53_man_roster_stays_dnp(self, monkeypatch):
        # IR / practice squad / a name that failed to match: void, never 0
        po = self._po(monkeypatch, roster=("Puka Nacua",))
        assert po._dressed_with_zero(_nfl_summary(), "Konata Mumpfield") is False

    def test_grader_writes_zero_not_dnp(self, monkeypatch):
        po = self._po(monkeypatch)
        s = _nfl_summary()
        s["header"] = {"competitions": [{"status": {"type": {"completed": True}}}]}
        monkeypatch.setattr(po, "_get_scoreboard", lambda *a: [])
        monkeypatch.setattr(po, "_find_event_id", lambda *a: "1")
        monkeypatch.setattr(po, "_get_summary", lambda *a: s)
        monkeypatch.setattr(po, "_is_completed", lambda *a: True)
        from datetime import date
        prop = {"sport": "NFL", "player": "Konata Mumpfield", "team": "Los Angeles Rams",
                "opponent": "Kansas City Chiefs", "prop_type": "Receptions Over",
                "side": "No", "line": 3, "market_line": 3, "model_line": 3}
        rows = po.check_prop_outcomes([prop], date(2026, 12, 3))
        assert rows and rows[0].get("dnp") is not True
        assert rows[0]["actual_stat"] == 0.0

    def test_live_card_mirrors_it(self):
        import shutil, subprocess
        if not shutil.which("node"):
            import pytest; pytest.skip("node not installed")
        from tests.test_prop_hit_rate import _js_func, _JS_PATH
        src = open(_JS_PATH, encoding="utf-8").read()
        start = src.index("  var BOX_LISTS_ONLY_INVOLVED")
        end = src.index("  // ⚠️ KALSHI RUNG RULE")
        pre = ['var ESPN = {NFL: "https://x/football/nfl/scoreboard?dates=1"};']
        i = src.index("var PROP_NAME_SUFFIX"); pre.append(src[i:src.index(";", i) + 1])
        pre += [_js_func(src, f) for f in ("stripAccents", "propNameKey", "propTranslit",
                                           "propResolveName")]
        body = (src[start:end] +
                "_rosterCache['https://x/football/nfl/teams/14/roster']=['Konata Mumpfield','Ty Simpson'];"
                "_rosterCache['https://x/football/nfl/teams/12/roster']=['Travis Kelce'];"
                f"var S={json.dumps(_nfl_summary())};"
                "var U=" + json.dumps(_nfl_summary(publish_both=False)) + ";"
                "console.log(JSON.stringify([dressedWithZero(S,'Konata Mumpfield','NFL'),"
                "dressedWithZero(S,'Ty Simpson','NFL'), dressedWithZero(U,'Konata Mumpfield','NFL'),"
                "dressedWithZero(S,'Some Guy','NFL'), dressedWithZero(S,'Konata Mumpfield','NHL')]))")
        out = subprocess.run(["node", "-e", "\n".join(pre) + "\n" + body],
                             capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr
        assert json.loads(out.stdout) == [True, False, False, False, False]


def test_live_bench_coach_decision_is_not_a_scratch():
    """Dec 4 2026: ESPN tags every bench player not yet checked in as
    didNotPlay / COACH'S DECISION during a live game (Wiggins, Q1)."""
    import shutil, subprocess
    if not shutil.which("node"):
        import pytest; pytest.skip("node not installed")
    from tests.test_prop_hit_rate import _js_func, _JS_PATH
    src = open(_JS_PATH, encoding="utf-8").read()
    i = src.index("var PROP_NAME_SUFFIX")
    pre = [src[i:src.index(";", i) + 1]]
    pre += [_js_func(src, f) for f in ("stripAccents", "propNameKey", "propTranslit",
                                       "propResolveName", "benchNotYetIn")]
    box = {"boxscore": {"players": [{"statistics": [{"athletes": [
        {"athlete": {"displayName": "Aaron Wiggins"}, "didNotPlay": True, "reason": "COACH'S DECISION", "stats": []},
        {"athlete": {"displayName": "Hurt Guy"}, "didNotPlay": True, "reason": "INJURY/ILLNESS", "stats": []},
    ]}]}]}}
    body = (f"var S={json.dumps(box)};console.log(JSON.stringify(["
            "benchNotYetIn(S,'Aaron Wiggins'), benchNotYetIn(S,'Hurt Guy'), benchNotYetIn(S,'Nobody')]))")
    out = subprocess.run(["node", "-e", "\n".join(pre) + "\n" + body],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, False, False]
    # and it is only consulted for a game still in progress
    assert "!isFinal && benchNotYetIn(summary, player)) stat = 0" in src
