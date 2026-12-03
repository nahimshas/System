"""Dec 2 2026: Kalshi CLV for prop candidates + props in the nightly debrief.
Display-and-log only — props never touch the budget record, P&L or governors."""
import inspect
import json
from pathlib import Path

import pytest


def _row(player, side, rung, ticker, shown=False, start="2026-12-03T00:00:00Z", **kw):
    return {"player": player, "prop_type": "Threes Over", "side": side, "rung": rung,
            "sport": "nba", "date": "2026-12-02", "kalshi_ticker": ticker,
            "commence_time": start, "first_seen_at": "2026-12-02T16:00:00Z",
            "shown": shown, "price": 0.77, "h": 21, "n": 22, "profit_target": 6.51, **kw}


@pytest.fixture
def plog(tmp_path, monkeypatch):
    from src.state import prop_log
    monkeypatch.setattr(prop_log, "PROP_LOG_DIR", tmp_path)
    return tmp_path


def _write(path: Path, rows):
    path.write_text(json.dumps({"schema_version": 1, "date": "2026-12-02",
                                "entries": {f"k{i}": r for i, r in enumerate(rows)}}))


class TestPropClv:
    def test_yes_and_no_share_one_fetch_and_mirror(self, plog, monkeypatch):
        from src.data import kalshi_clv
        calls = []

        def fake(series, ticker, side, pick_dt, close_dt):
            calls.append((series, ticker, side))
            return 0.75, 0.80
        monkeypatch.setattr(kalshi_clv, "prices_at", fake)
        _write(plog / "2026-12-02.json", [
            _row("Cam Spencer", "Yes", 1.0, "KXNBA3PT-26DEC02MEMDET-MEMCSPENCER-1", shown=True),
            _row("Cam Spencer", "No", 1.0, "KXNBA3PT-26DEC02MEMDET-MEMCSPENCER-1"),
            _row("Future Guy", "Yes", 1.0, "KXNBA3PT-X-1", start="2999-01-01T00:00:00Z"),
        ])
        st = kalshi_clv.update_prop_log_kalshi_clv(since="2026-12-02")
        assert calls == [("KXNBA3PT", "KXNBA3PT-26DEC02MEMDET-MEMCSPENCER-1", "yes")]
        assert st["stamped"] == 2 and st["skipped_not_started"] == 1
        e = json.loads((plog / "2026-12-02.json").read_text())["entries"]
        assert e["k0"]["kalshi_clv"] == pytest.approx(0.05)       # Yes: price rose → +
        assert e["k1"]["kalshi_clv"] == pytest.approx(-0.05)      # No: mirror
        assert e["k1"]["kalshi_prob_at_pick"] == pytest.approx(0.25)
        assert "kalshi_clv" not in e["k2"]

    def test_gives_up_after_three_attempts(self, plog, monkeypatch):
        from src.data import kalshi_clv
        monkeypatch.setattr(kalshi_clv, "prices_at", lambda *a: (None, None))
        _write(plog / "2026-12-02.json", [_row("A B", "Yes", 1.0, "KXNBA3PT-T-1")])
        for _ in range(5):
            kalshi_clv.update_prop_log_kalshi_clv(since="2026-12-02")
        e = json.loads((plog / "2026-12-02.json").read_text())["entries"]["k0"]
        assert e["clv_attempts"] == 3 and e.get("kalshi_clv") is None

    def test_selector_logs_the_ticker(self):
        from src.models import prop_hit_rate
        assert '"kalshi_ticker": row.get("kalshi_ticker")' in inspect.getsource(prop_hit_rate)


class TestDebriefProps:
    def test_props_section_from_card_and_log(self, plog):
        from src.report import debrief_builder as db
        _write(plog / "2026-12-02.json", [
            _row("Cam Spencer", "Yes", 1.0, "T1", shown=True, outcome_graded=True, hit=True,
                 actual=3.0, kalshi_clv=0.012),
            _row("Karl-Anthony Towns", "Yes", 10.0, "T2", shown=True, outcome_graded=True,
                 dnp=True, hit=None, actual=None),
            _row("Aaron Wiggins", "Yes", 1.0, "T3", shown=True, outcome_graded=True, hit=False,
                 actual=0.0),
        ])
        state = {"props": [
            {"player": "Cam Spencer", "prop_type": "Threes Over", "side": "Yes", "market_line": 1.0,
             "price": 0.77, "sport": "NBA", "team": "Memphis Grizzlies"},
            {"player": "Karl-Anthony Towns", "prop_type": "Threes Over", "side": "Yes",
             "market_line": 10.0, "price": 0.82, "sport": "NBA"},
            {"player": "Aaron Wiggins", "prop_type": "Threes Over", "side": "Yes", "market_line": 1.0,
             "price": 0.84, "sport": "NBA"},
            {"player": "Not Graded", "prop_type": "Threes Over", "side": "Yes", "market_line": 1.0,
             "price": 0.80, "sport": "NBA"},
        ]}
        out = db._props_for("2026-12-02", state)
        assert [p["result"] for p in out] == ["WON", "DNP", "LOST", "PENDING"]
        assert out[0]["label"] == "Yes 1+ threes" and out[0]["clv_pct"] == 1.2
        assert out[0]["stake_line"] == "$25 bet: +$6.51"
        assert out[2]["stake_line"] == "$25 bet: -$25.00"
        html = db._prop_card(out[1])
        assert "Did not play — not counted" in html

    def test_props_never_enter_budget_numbers(self):
        from src.report import debrief_builder as db
        src = inspect.getsource(db.build)
        # budget P&L / record / CLV are computed from budget_results/budget_clvs only
        assert "props_out" not in src.split("budget_pnl = ")[1].split("\n")[0]
        assert '"props_record"' in src and '"props": props_out' in src

    def test_pwa_debrief_renders_props(self):
        t = Path("src/report/templates/report_spa.html").read_text()
        assert "data-debrief-prop" in t and "entry.props_record" in t


def test_nightly_workflow_commits_prop_log():
    y = Path(".github/workflows/results_snapshot.yml").read_text()
    assert "state/prop_log/" in y
    s = Path("src/data/results_snapshot.py").read_text()
    assert "update_prop_log_kalshi_clv" in s and "_prop_log.settle(" in s
