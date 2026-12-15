"""Every `_lv.get("name")` in an analyzer's decision stamp must name a local that
function actually assigns. Dec 14 2026: NFL read `blended_total` (an NBA/NHL
name) and logged expected_total=None on every row, which silently left NFL
alternate totals unscored. A wrong name fails silently, so check them all."""
import ast
from pathlib import Path

# Known, harmless: derived values these sports never compute (logged as None
# on purpose), so they stay out of the check until someone wires them.
KNOWN = {
    "analyze_nfl_game": {"rest_diff"},
    "analyze_mls_game": {"away_disp_line", "home_disp_line", "market_line"},
    "analyze_wc_game": {"market_line"},
}


def test_stamp_reads_only_assigned_locals():
    tree = ast.parse(Path("src/models/edge_finder.py").read_text())
    bad = {}
    for fn in tree.body:
        if not (isinstance(fn, ast.FunctionDef) and fn.name.startswith("analyze_")):
            continue
        assigned = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        assigned |= {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
        gets = {
            n.args[0].value for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "get" and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "_lv" and n.args and isinstance(n.args[0], ast.Constant)
        }
        miss = gets - assigned - KNOWN.get(fn.name, set())
        if miss:
            bad[fn.name] = sorted(miss)
    assert not bad, bad
