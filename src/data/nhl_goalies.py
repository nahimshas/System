"""Tonight's NHL starting goalies and how many goals each saves per game.

WHY (Dec 6 2026): the NHL model priced every game without knowing who was in
net. Measured on 480 games this season (Oct 1 - Dec 5), using the actual
starters from the NHL's own game logs:
  - the 9am Kalshi price already moves with goalie quality, but not enough.
    Home win rate minus the 9am price rose +21pp per goal/game of goalie gap,
    and it held in both halves of the season (+18.6 and +21.1);
  - a goalie-only adjustment fitted on Oct 1-Nov 7 beat the market's own
    log-loss on Nov 7-Dec 5 (+4.3 milli), where our moneyline model alone
    added nothing;
  - inside our model, at the natural rate of 1 goal saved = 1 goal of
    margin (NOT fitted), the model's picks went from +2.2pp to +3.9pp vs price.
Checkpoint: `nhl_starting_goalies`.

Sources, both free and keyless:
  - ESPN scoreboard `competitors[].probables` (probableStartingGoalie, with
    status "Expected" or "Confirmed");
  - NHL stats API goalie summary: one call per season gives every goalie's
    shots against / saves.

Quality = shrunk save % above league average x shots per game, in GOALS per
game. Shrinkage: last season counts at half weight, plus 1200 shots at the
league average. These are the exact constants the Dec 6 measurement used.

Fail-open everywhere: any failure returns {}, and the model then prices the
game exactly as it did before this module existed.
"""

from __future__ import annotations

import logging
from datetime import date as _date
from typing import Any, Dict, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

SUMMARY_URL = "https://api.nhle.com/stats/rest/en/goalie/summary"
GOALIE_SHRINK_SHOTS = 1200     # shots of league-average goaltending added
GOALIE_PRIOR_WEIGHT = 0.5      # last season's shots/saves count at this weight
GOALIE_SHOTS_PER_GAME = 29.0   # converts save % above average into goals/game

_summary_cache: Dict[str, list] = {}


def _season_ids(d: _date) -> Tuple[str, str]:
    """('20262027', '20252026') for any date in the 2026-27 season."""
    y = d.year if d.month >= 9 else d.year - 1
    return f"{y}{y + 1}", f"{y - 1}{y}"


def _summary(season_id: str) -> list:
    if season_id in _summary_cache:
        return _summary_cache[season_id]
    rows: list = []
    try:
        r = requests.get(SUMMARY_URL, params={
            "limit": -1,
            "cayenneExp": f"seasonId={season_id} and gameTypeId=2",
        }, timeout=15)
        r.raise_for_status()
        rows = r.json().get("data", []) or []
    except Exception as e:
        logger.warning(f"NHL goalie summary {season_id} unavailable: {e}")
    _summary_cache[season_id] = rows
    return rows


def quality_table(d: _date) -> Dict[str, Dict[str, Any]]:
    """{goalie full name: {gsaa_pg, shots, starts}} for the season containing d."""
    cur_id, prev_id = _season_ids(d)
    cur, prev = _summary(cur_id), _summary(prev_id)
    if not cur:
        return {}
    sa = sum(r.get("shotsAgainst") or 0 for r in cur)
    sv = sum(r.get("saves") or 0 for r in cur)
    if sa <= 0:
        return {}
    league = sv / sa
    prev_by_id = {r.get("playerId"): r for r in prev}
    out: Dict[str, Dict[str, Any]] = {}
    for r in cur:
        p = prev_by_id.get(r.get("playerId")) or {}
        shots = (r.get("shotsAgainst") or 0) + GOALIE_PRIOR_WEIGHT * (p.get("shotsAgainst") or 0)
        saves = (r.get("saves") or 0) + GOALIE_PRIOR_WEIGHT * (p.get("saves") or 0)
        shrunk = (saves + GOALIE_SHRINK_SHOTS * league) / (shots + GOALIE_SHRINK_SHOTS)
        name = r.get("goalieFullName")
        if name:
            out[name] = {
                "gsaa_pg": round((shrunk - league) * GOALIE_SHOTS_PER_GAME, 4),
                "shots": int(r.get("shotsAgainst") or 0),
                "starts": int(r.get("gamesStarted") or 0),
            }
    # Goalies with no game yet this season still have a prior.
    for r in prev:
        name = r.get("goalieFullName")
        if not name or name in out:
            continue
        shots = GOALIE_PRIOR_WEIGHT * (r.get("shotsAgainst") or 0)
        saves = GOALIE_PRIOR_WEIGHT * (r.get("saves") or 0)
        shrunk = (saves + GOALIE_SHRINK_SHOTS * league) / (shots + GOALIE_SHRINK_SHOTS)
        out[name] = {"gsaa_pg": round((shrunk - league) * GOALIE_SHOTS_PER_GAME, 4),
                     "shots": 0, "starts": 0}
    return out


def _probable(competitor: Dict) -> Optional[Dict[str, str]]:
    for p in competitor.get("probables") or []:
        if p.get("name") == "probableStartingGoalie":
            ath = p.get("athlete") or {}
            name = ath.get("fullName") or ath.get("displayName")
            if name:
                return {"name": name,
                        "status": ((p.get("status") or {}).get("name") or "").strip()}
    return None


def slate_goalies(today: str) -> Dict[str, Dict[str, Any]]:
    """{ESPN team displayName: {name, status, gsaa_pg | None}} for today's games.

    Keyed by ESPN displayName, the same key every NHL ctx dict uses.
    """
    try:
        from src.data.game_types import _fetch_events
        from src.data.player_names import resolve
        d = _date.fromisoformat(today)
        table = quality_table(d)
        pool = list(table)
        out: Dict[str, Dict[str, Any]] = {}
        for ev in _fetch_events("nhl", d.strftime("%Y%m%d")):
            for comp in (ev.get("competitions") or [{}])[0].get("competitors", []):
                team = (comp.get("team") or {}).get("displayName")
                pr = _probable(comp)
                if not team or not pr:
                    continue
                hit, _tier = resolve(pr["name"], pool) if pool else (None, "")
                if hit is None and pool:
                    logger.warning(f"NHL goalie not matched to NHL stats: {pr['name']} ({team})")
                out[team] = {
                    "name": pr["name"], "status": pr["status"],
                    "gsaa_pg": table[hit]["gsaa_pg"] if hit else None,
                    "starts": table[hit]["starts"] if hit else None,
                }
        logger.info(f"NHL starting goalies: {len(out)} teams, "
                    f"{sum(1 for v in out.values() if v['gsaa_pg'] is not None)} rated")
        return out
    except Exception as e:
        logger.warning(f"NHL starting goalies unavailable (non-fatal): {e}")
        return {}
