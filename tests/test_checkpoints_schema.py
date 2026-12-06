"""Every checkpoint must carry the fields the weekly health report reads.

Dec 6 2026: three entries written without "title" (and with status "pending",
which the evaluator treats as resolved, so they would never have come due)
crashed the Weekly Model Health workflow outright.
"""
import json

REQUIRED = ("id", "title", "status", "type", "evaluate_after", "rationale")
STATUSES = {"open", "resolved", "closed", "superseded", "pass", "fail", "passed", "failed"}


def _cps():
    return json.load(open("tools/analysis/checkpoints.json", encoding="utf-8"))["checkpoints"]


def test_required_fields():
    for cp in _cps():
        missing = [k for k in REQUIRED if not cp.get(k)]
        assert not missing, f"{cp.get('id')}: missing {missing}"


def test_ids_unique():
    ids = [cp["id"] for cp in _cps()]
    assert len(ids) == len(set(ids))


def test_no_pending_status():
    # "pending" is silently treated as resolved by evaluate_checkpoints
    assert not [cp["id"] for cp in _cps() if cp.get("status") == "pending"]


def test_health_report_runs_over_real_checkpoints():
    from tools.analysis import health_report
    res = health_report.evaluate_checkpoints(today="2026-12-06")
    assert len(res) == len(_cps())
    assert not [r for r in res if str(r.get("verdict", "")).startswith("error")]
