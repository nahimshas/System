"""Starter / bench label for a prop card (user, Dec 7 2026). DISPLAY ONLY.

Shown in small grey text after the jersey/position on each prop card. Never
selects, ranks or sizes anything, and every path fails open to None (no label).

Sources, one per sport, chosen because each is the ground truth ESPN has:

* NBA — the box score of the player's MOST RECENT game carries a `starter`
  flag per athlete. "Starter" if he started that game, else "Bench". Most
  recent rather than a season majority on purpose: a role change (a player
  moved into the lineup) is exactly what the label should show.
* NFL — box scores carry no starter flag, so the team's ESPN depth chart
  (offense) is used: first on the chart at any position = "Starter", else
  "Backup". Three WR slots (wr1/wr2/wr3) each have their own first name.
* NHL — no label. Every dressed skater plays; ESPN's NHL depth chart was
  checked live (Dec 7 2026) and is stale and inconsistent (it listed a player
  on the wrong team and the same player at two positions).

Only the ~5 picks per sport shown on the card are looked up, so the cost is a
handful of cached requests per run.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from src.data import player_logs

logger = logging.getLogger(__name__)

_summary_cache: Dict[str, Optional[Dict[str, Any]]] = {}
_depth_cache: Dict[str, Optional[Dict[str, int]]] = {}


def _summary(path: str, event_id: str) -> Optional[Dict[str, Any]]:
    if event_id not in _summary_cache:
        _summary_cache[event_id] = player_logs._get_json(
            f"https://site.api.espn.com/apis/site/v2/sports/{path}/summary?event={event_id}")
    return _summary_cache[event_id]


def started_in_box(summary: Optional[Dict[str, Any]], athlete_id: str) -> Optional[bool]:
    """True/False if the box score lists him with a starter flag, else None."""
    try:
        for team in (summary or {}).get("boxscore", {}).get("players") or []:
            for grp in team.get("statistics") or []:
                for a in grp.get("athletes") or []:
                    if str((a.get("athlete") or {}).get("id")) == str(athlete_id):
                        s = a.get("starter")
                        return None if s is None else bool(s)
    except Exception:
        pass
    return None


def depth_ranks(chart: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """{athlete_id: best (lowest) 0-based depth across OFFENSE positions}.

    The offense chart is the one listing a QB; defense/special teams are
    ignored because no prop on the ladder is a defensive stat line."""
    out: Dict[str, int] = {}
    for ch in (chart or {}).get("depthchart") or []:
        pos = ch.get("positions") or {}
        if "qb" not in pos:
            continue
        for _k, v in pos.items():
            for i, a in enumerate(v.get("athletes") or []):
                aid = str(a.get("id") or "")
                if aid and (aid not in out or i < out[aid]):
                    out[aid] = i
    return out


def _nfl_depth(team_id: str) -> Optional[Dict[str, int]]:
    if team_id not in _depth_cache:
        d = player_logs._get_json(
            f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/teams/{team_id}/depthcharts")
        _depth_cache[team_id] = depth_ranks(d) if d else None
    return _depth_cache[team_id]


def role(sport: str, athlete_id: Optional[str], log: Any = None,
         team_id: Optional[str] = None) -> Optional[str]:
    """"Starter" / "Bench" (NBA), "Starter" / "Backup" (NFL), else None."""
    try:
        sp = (sport or "").upper()
        if not athlete_id:
            return None
        if sp == "NBA":
            games = getattr(log, "games", None) or []
            ev = next((g.get("event_id") for g in games if g.get("event_id")), None)
            if not ev:
                return None
            s = started_in_box(_summary(player_logs.espn_path(sp), str(ev)), athlete_id)
            return None if s is None else ("Starter" if s else "Bench")
        if sp == "NFL" and team_id:
            ranks = _nfl_depth(str(team_id))
            if not ranks or str(athlete_id) not in ranks:
                return None
            return "Starter" if ranks[str(athlete_id)] == 0 else "Backup"
    except Exception as e:
        logger.debug(f"role lookup failed for {sport} {athlete_id}: {e}")
    return None
