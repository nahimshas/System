"""Alternate-line log: every Kalshi spread/total rung we priced, shown or not.

Added Dec 6 2026 with src/models/alt_lines.py. DISPLAY-AND-LOG ONLY, and
SEPARATE from the shadow log for the same reason as the prop log: thousands of
rungs a night must never teach calibration or the governors anything.

It is also what the PWA reads to show the day's alternate lines, so a
code-only redeploy and a re-run both render the same picks without threading a
new list through the picks-state machinery.

Daily shards (state/alt_log/YYYY-MM-DD.json), idempotent stable key
date|sport|game|market|side|line, the first price seen is never overwritten,
rows freeze once their game starts, and nothing here raises into the caller.
Graded from ESPN final scores with the decision log's own grader.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

ALT_LOG_DIR = Path("state/alt_log")
SCHEMA_VERSION = 1
_FIRST_ONLY = ("ask_at_first", "mid_at_first", "first_seen_at")


def _path(d: date) -> Path:
    return ALT_LOG_DIR / f"{d.isoformat()}.json"


def _load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "date": path.stem, "entries": {}}
    try:
        with open(path) as f:
            data = json.load(f)
        data.setdefault("entries", {})
        return data
    except Exception as e:
        logger.warning(f"Alt log {path} unreadable ({e}); starting fresh")
        return {"schema_version": SCHEMA_VERSION, "date": path.stem, "entries": {}}


def _save(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, default=str)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _key(d: date, r: Dict[str, Any]) -> str:
    return f"{d.isoformat()}|{r['sport']}|{r['game']}|{r['market']}|{r['side']}|{r['line']}"


def _started(ct: str) -> bool:
    try:
        return datetime.fromisoformat(str(ct).replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    except Exception:
        return False


def record(run_date: date, rows: List[Dict[str, Any]]) -> int:
    """Upsert scored rungs. Returns rows written. Never raises."""
    try:
        if not rows:
            return 0
        path = _path(run_date)
        data = _load(path)
        ent = data["entries"]
        now = datetime.now(timezone.utc).isoformat()
        n = 0
        # A rung shown earlier today but no longer shown is demoted only if its
        # game has not started; a started game keeps what the user saw.
        sports = {r.get("sport") for r in rows}
        for k, e in ent.items():
            if e.get("sport") not in sports:
                continue          # called once per sport: never touch the others
            if not (e.get("game_locked") or _started(e.get("commence_time", ""))):
                e["shown"], e["rank"] = False, None
        for r in rows:
            k = _key(run_date, r)
            old = ent.get(k)
            if old and (old.get("game_locked") or _started(old.get("commence_time", ""))):
                old["game_locked"] = True
                continue
            new = dict(r)
            new["date"] = run_date.isoformat()
            new["last_updated_at"] = now
            if old:
                for f in _FIRST_ONLY:
                    if old.get(f) is not None:
                        new[f] = old[f]
                for f in ("outcome", "settled_at"):
                    if old.get(f) is not None:
                        new[f] = old[f]
            new.setdefault("ask_at_first", r.get("ask"))
            new.setdefault("mid_at_first", r.get("mid"))
            new.setdefault("first_seen_at", now)
            ent[k] = new
            n += 1
        _save(path, data)
        logger.info(f"Alt-line log: {n} rung(s) recorded, "
                    f"{sum(1 for e in ent.values() if e.get('shown'))} shown")
        return n
    except Exception as e:
        logger.warning(f"Alt-line log write failed (non-fatal): {e}")
        return 0


def shown_for(d: date) -> List[Dict[str, Any]]:
    """The day's shown alternate lines, rank order. [] on any problem."""
    try:
        ent = _load(_path(d))["entries"]
        rows = [e for e in ent.values() if e.get("shown")]
        return sorted(rows, key=lambda e: (e.get("sport") or "", e.get("rank") or 99))
    except Exception:
        return []


def settle(today: date, lookback_days: int = 7) -> int:
    """Grade rungs from finished games (both sides, shown or not)."""
    try:
        from datetime import timedelta
        from src.state.decision_log import _grade_candidate
        from src.data.outcome_checker import (
            ESPN_SPORT_PATHS, _fetch_espn_final_scores,
            _fetch_watchlist_final_scores, _find_game_score)
        graded = 0
        for i in range(1, lookback_days + 1):
            d = today - timedelta(days=i)
            path = _path(d)
            if not path.exists():
                continue
            data = _load(path)
            pending = [e for e in data["entries"].values() if e.get("outcome") is None]
            if not pending:
                continue
            cache: Dict[str, Dict] = {}
            now = datetime.now(timezone.utc).isoformat()
            changed = False
            for e in pending:
                sp = (e.get("sport") or "").upper()
                if sp not in cache:
                    try:
                        cache[sp] = (_fetch_espn_final_scores(sp, d) if sp in ESPN_SPORT_PATHS
                                     else _fetch_watchlist_final_scores(sp, d)) or {}
                    except Exception:
                        cache[sp] = {}
                parts = str(e.get("game", "")).split(" @ ")
                if len(parts) != 2:
                    continue
                sd = _find_game_score(cache[sp], parts[1].strip(), parts[0].strip())
                if not sd:
                    continue
                cand = {"market_type": e["market"], "side": e["side"], "line": e["line"],
                        "home_team": e.get("home_team"), "away_team": e.get("away_team"),
                        "sport": sp}
                res = _grade_candidate(cand, sd["home_score"], sd["away_score"])
                if res:
                    e["outcome"], e["settled_at"] = res, now
                    graded += 1
                    changed = True
            if changed:
                _save(path, data)
        if graded:
            logger.info(f"Alt-line log: {graded} rung(s) graded")
        return graded
    except Exception as e:
        logger.warning(f"Alt-line settlement failed (non-fatal): {e}")
        return 0


# ── Analytics panel (Dec 10 2026) ─────────────────────────────────────────
# Performance of the alternate lines that were SHOWN on the card, for the
# Analytics tab's "Alt Lines Performance" section and its before/since
# switch. Read-only. Dates are compared as full "YYYY-MM-DD" strings, which
# order correctly across a year change.

ALT_STAKE = 25.0


def _pnl(price: float, won: bool) -> float:
    """$ result of a flat $25 buy at `price`, before fees."""
    return ALT_STAKE * (1.0 - price) / price if won else -ALT_STAKE


def _group(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    wins = sum(1 for r in rows if r["won"])
    sp = sum(r["price"] for r in rows)
    pnl = sum(_pnl(r["price"], r["won"]) for r in rows)
    return {
        "n": n, "wins": wins, "losses": n - wins,
        "sum_price": round(sp, 4), "pnl_sum": round(pnl, 2),
        "win_rate": round(wins / n * 100, 1) if n else None,
        "mean_price": round(sp / n * 100, 1) if n else None,
        "edge_pp": round((wins - sp) / n * 100, 1) if n else None,
        "pnl": round(pnl, 2),
    }


def graded_shown(before_date: str = None) -> List[Dict[str, Any]]:
    """Every shown, graded alt line as {date, sport, market, price, won}.
    `before_date` keeps only dates strictly before it (the live page adds
    today's results itself, so today's must not be in the baseline)."""
    out: List[Dict[str, Any]] = []
    try:
        for path in sorted(ALT_LOG_DIR.glob("*.json")):
            for e in _load(path)["entries"].values():
                if not e.get("shown") or e.get("outcome") not in ("win", "loss"):
                    continue
                d = str(e.get("date") or path.stem)
                if before_date and d >= before_date:
                    continue
                price = e.get("ask_at_first") or e.get("ask")
                try:
                    price = float(price)
                except (TypeError, ValueError):
                    continue
                if not 0 < price < 1:
                    continue
                out.append({"date": d, "sport": e.get("sport") or "",
                            "market": e.get("market") or "",
                            "price": price, "won": e["outcome"] == "win"})
    except Exception as ex:
        logger.warning(f"Alt-line performance read failed (non-fatal): {ex}")
    return out


def performance(rows: List[Dict[str, Any]], start: str = None, end: str = None,
                sports: List[str] = None, markets: List[str] = None) -> Dict[str, Any]:
    all_rows = rows
    """One period's stats: start <= date < end. `sports`/`markets` seed
    zero rows so every period lists the same leagues and markets."""
    sel = [r for r in rows
           if (not start or r["date"] >= start) and (not end or r["date"] < end)]
    sp_list = list(sports or [])
    for r in sel:
        if r["sport"] not in sp_list:
            sp_list.append(r["sport"])
    mk_list = list(markets or [])
    for r in sel:
        if r["market"] not in mk_list:
            mk_list.append(r["market"])
    return {
        "all": _group(sel),
        "by_sport": {s: _group([r for r in sel if r["sport"] == s]) for s in sp_list},
        "by_market": {m: _group([r for r in sel if r["market"] == m]) for m in mk_list},
        # Dec 27 2026 (user): Spread and Total inside each league. Every
        # league x market seen in ANY period is listed, so periods line up.
        "by_sport_market": {
            sp: {m: _group([r for r in sel if r["sport"] == sp and r["market"] == m])
                 for m in mk_list
                 if any(r["sport"] == sp and r["market"] == m for r in (all_rows or sel))}
            for sp in sp_list},
    }
