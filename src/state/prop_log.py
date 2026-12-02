"""Prop candidate log — every prop the hit-rate scorer evaluated, made AND rejected.

Added Dec 2 2026 (user: "record all these things ... so we can fine tune
things later"). The props equivalent of the decision log, and SEPARATE from
the shadow log for the same reason the decision log is: the shadow log feeds
calibration and the CLV governor for the money markets, and ~1,000 prop
candidates a night must never teach those engines anything.

What a row holds:
  • the bet: sport, game, player, team, opponent, prop_type, stat, rung, side
  • the price: ask paid, mid, spread, FIRST price seen (never overwritten)
  • the estimate: h, n, h/(n+1), edge, growth, profit on the $25 target
  • what happened to it: passed_edge, passed_pay, shown (the card), card_rank
  • every matchup feature from src/models/prop_matchup.py, incl. the
    Option A adjusted record and the Option B flag — LOGGED, not used
  • the outcome, graded next morning from the ESPN box score: actual, hit, dnp

⚠️ This is the ONLY place rejected props exist. The verdict on matchup
features ("among props at the same price, do good matchups hit more?") is
impossible without the rejected rows, and a feature only has history from
the day it is written down — there is no backfill.

Design mirrors the decision log (but DAILY-sharded, see _shard_path): idempotent stable key,
game-locked after commence_time, never raises into the caller.

Stable key: date | sport | player | prop_type | side | rung
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

PROP_LOG_DIR = Path("state/prop_log")
SCHEMA_VERSION = 1

#: Fields refreshed on a re-run before the game starts. Everything else that
#: was set first (first price, first-seen time) is preserved.
_FIRST_ONLY = ("price_at_first", "first_seen_at")


def _shard_path(d: date) -> Path:
    # ⚠️ DAILY shards, unlike the monthly shadow/decision logs: ~1,000 rows
    # (~1.2 MB) a night means a monthly file would be rewritten — and stored
    # again by git — every morning while it grows to ~40 MB. A daily file is
    # written once and touched once more when it is graded.
    return PROP_LOG_DIR / f"{d.isoformat()}.json"


def _load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "date": path.stem, "entries": {}}
    try:
        with open(path) as f:
            data = json.load(f)
        data.setdefault("entries", {})
        return data
    except Exception as e:
        # A corrupt shard must not be silently replaced by an empty one.
        raise RuntimeError(f"prop_log shard unreadable: {path}: {e}")


def _save(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            # Compact on purpose: ~1,000 rows a night.
            json.dump(data, f, separators=(",", ":"), default=str)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def stable_key(d: str, sport: str, player: str, prop_type: str, side: str, rung: Any) -> str:
    return f"{d}|{sport}|{player}|{prop_type}|{side}|{float(rung):g}"


def _started(commence_time: str) -> bool:
    try:
        ct = datetime.fromisoformat(str(commence_time).replace("Z", "+00:00"))
        return datetime.now(timezone.utc) >= ct
    except Exception:
        return False


def record_candidates(slate_date: str, sport: str, rows: List[Dict[str, Any]]) -> int:
    """Upsert this slate's candidates. Returns rows written. Never raises."""
    if not rows or not slate_date:
        return 0
    try:
        d = date.fromisoformat(slate_date)
        path = _shard_path(d)
        data = _load(path)
        entries = data["entries"]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        n = 0
        for r in rows:
            k = stable_key(slate_date, sport, r["player"], r["prop_type"], r["side"], r["rung"])
            old = entries.get(k)
            if old is not None and (old.get("outcome_graded") or _started(old.get("commence_time", ""))):
                continue   # game-locked / already graded: frozen
            row = {**r, "date": slate_date, "sport": sport, "last_seen_at": now}
            if old is None:
                row["price_at_first"] = r.get("price")
                row["first_seen_at"] = now
            else:
                for f_ in _FIRST_ONLY:
                    if f_ in old:
                        row[f_] = old[f_]
                # "shown" is sticky: a prop on the morning card stays marked
                # even if a later re-run (e.g. the min_edge=0 display pass)
                # evaluates it without placing it.
                if old.get("shown") and not row.get("shown"):
                    row["shown"] = True
                    row["card_rank"] = old.get("card_rank")
            entries[k] = row
            n += 1
        _save(path, data)
        return n
    except Exception as e:
        logger.warning(f"prop_log record failed (non-fatal): {e}")
        return 0


def settle(today: date, lookback_days: int = 3) -> int:
    """Grade every ungraded candidate from the last `lookback_days` days.

    Uses the same box-score grader as the card's props
    (prop_outcomes.check_prop_outcomes), so a candidate and a shown prop on
    the same rung can never be graded differently. Never raises.
    """
    try:
        from src.data.prop_outcomes import check_prop_outcomes
    except Exception as e:
        logger.warning(f"prop_log settle unavailable: {e}")
        return 0
    graded = 0
    for back in range(lookback_days, -1, -1):
        d = today - timedelta(days=back)
        try:
            path = _shard_path(d)
            if not path.exists():
                continue
            data = _load(path)
            todo = [(k, e) for k, e in data["entries"].items()
                    if e.get("date") == d.isoformat() and not e.get("outcome_graded")]
            if not todo:
                continue
            props = [{
                "sport": e["sport"], "player": e["player"], "team": e.get("team", ""),
                "opponent": e.get("opponent", ""), "prop_type": e["prop_type"],
                "model_line": e.get("rung"), "market_line": e.get("rung"),
                "side": e.get("side"), "_key": k,
            } for k, e in todo]
            # The grader logs one INFO line per prop; ~1,000 here would bury
            # the run log, so it is quietened for this call only.
            _po = logging.getLogger("src.data.prop_outcomes")
            _lvl = _po.level
            _po.setLevel(logging.WARNING)
            try:
                results = check_prop_outcomes(props, d)
            finally:
                _po.setLevel(_lvl)
            by_id = {}
            for res in results:
                by_id[(res["player"], res["prop_type"], res.get("side"),
                       float(res.get("market_line") or res.get("model_line") or 0))] = res
            n = 0
            for k, e in todo:
                res = by_id.get((e["player"], e["prop_type"], e.get("side"), float(e.get("rung") or 0)))
                if res is None:
                    continue
                e["actual"] = res.get("actual_stat")
                e["hit"] = res.get("hit")
                e["dnp"] = bool(res.get("dnp"))
                e["outcome_graded"] = True
                n += 1
            if n:
                _save(path, data)
                graded += n
        except Exception as ex:
            logger.warning(f"prop_log settle {d} failed (non-fatal): {ex}")
    if graded:
        logger.info(f"Prop candidate log: graded {graded} candidate(s)")
    return graded
