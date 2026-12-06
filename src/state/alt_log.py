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
