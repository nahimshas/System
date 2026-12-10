"""Analytics before/since switch (user, Dec 10 2026).

Props Model Accuracy and Alt Lines Performance each render All / Before /
Since a split date. Dates are compared as full ISO strings so the split stays
correct across a year change (the user asked for exactly that).
"""
import json

from src.data import outcome_checker as oc
from src.state import alt_log


def _hist(monkeypatch, rows):
    monkeypatch.setattr(oc, "_load_prop_history", lambda: rows)


ROWS = [
    {"date": "2026-11-30", "sport": "MLB", "prop_type": "Hits Over", "hit": True, "model_line": 1, "actual_stat": 2},
    {"date": "2026-12-01", "sport": "NBA", "prop_type": "Points Over", "hit": False, "model_line": 20, "actual_stat": 10},
    {"date": "2026-12-02", "sport": "NHL", "prop_type": "Goals Over", "hit": True, "model_line": 1, "actual_stat": 0},
    {"date": "2027-01-03", "sport": "NBA", "prop_type": "Points Over", "hit": True, "model_line": 10, "actual_stat": 12},
]


def test_periods_split_on_full_dates_across_new_year(monkeypatch):
    _hist(monkeypatch, ROWS)
    allv = oc.load_prop_accuracy()
    skel = {sp: list(t) for sp, t in allv["by_sport_type"].items()}
    before = oc.load_prop_accuracy(end="2026-12-02", skeleton=skel)
    since = oc.load_prop_accuracy(start="2026-12-02", skeleton=skel)
    assert (allv["total"], before["total"], since["total"]) == (4, 2, 2)
    # January 2027 lands in "since", never in "before" (a month/day compare
    # would put 01-03 before 12-02).
    assert since["by_sport_type"]["NBA"]["Points Over"]["total"] == 1
    assert before["by_sport_type"]["NBA"]["Points Over"]["total"] == 1


def test_missing_rows_read_as_zero_not_absent(monkeypatch):
    _hist(monkeypatch, ROWS)
    skel = {sp: list(t) for sp, t in oc.load_prop_accuracy()["by_sport_type"].items()}
    before = oc.load_prop_accuracy(end="2026-12-02", skeleton=skel)
    since = oc.load_prop_accuracy(start="2026-12-02", skeleton=skel)
    assert before["by_sport"]["NHL"]["total"] == 0
    assert before["by_sport_type"]["NHL"]["Goals Over"]["hit_rate"] is None
    assert since["by_sport"]["MLB"]["total"] == 0


def test_empty_period_is_a_zero_view_not_nothing(monkeypatch):
    _hist(monkeypatch, ROWS)
    v = oc.load_prop_accuracy(start="2030-01-01", skeleton={"NBA": ["Points Over"]})
    assert v["total"] == 0 and v["all"]["hit_rate"] is None
    assert v["by_sport"]["NBA"]["total"] == 0


def _alt(tmp_path, monkeypatch, entries_by_day):
    monkeypatch.setattr(alt_log, "ALT_LOG_DIR", tmp_path)
    for day, entries in entries_by_day.items():
        (tmp_path / f"{day}.json").write_text(json.dumps(
            {"schema_version": 1, "date": day,
             "entries": {str(i): dict(e, date=day) for i, e in enumerate(entries)}}))


def test_alt_performance_counts_only_shown_graded_lines(tmp_path, monkeypatch):
    _alt(tmp_path, monkeypatch, {
        "2026-12-08": [
            {"shown": True, "outcome": "loss", "sport": "NHL", "market": "Spread", "ask_at_first": 0.25},
            {"shown": False, "outcome": "win", "sport": "NHL", "market": "Spread", "ask_at_first": 0.5},
        ],
        "2027-01-02": [
            {"shown": True, "outcome": "win", "sport": "NBA", "market": "Total", "ask_at_first": 0.8},
            {"shown": True, "outcome": None, "sport": "NBA", "market": "Total", "ask_at_first": 0.8},
        ],
    })
    rows = alt_log.graded_shown()
    assert len(rows) == 2
    before = alt_log.performance(rows, end="2026-12-09", sports=["NBA", "NHL"])
    since = alt_log.performance(rows, start="2026-12-09", sports=["NBA", "NHL"])
    assert before["all"]["n"] == 1 and before["all"]["pnl"] == -25.0
    assert since["all"]["wins"] == 1 and since["all"]["pnl"] == 6.25   # 25 * 0.2 / 0.8
    assert before["by_sport"]["NBA"]["n"] == 0                           # zero row kept
    # today's rows are left to the live page
    assert len(alt_log.graded_shown(before_date="2027-01-02")) == 1
