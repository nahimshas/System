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


# ⚠️ Dec 30 2026: the stats REST summary started answering every season query
# with 400 "Unsupported request (SEASON)" on Dec 17, and because this module is
# fail-open the NHL model quietly priced every game for two weeks as if both
# goalies were league average. The web API's per-team club stats carry the
# same shotsAgainst / saves / gamesStarted, so they are the fallback: one call
# per team, rows aggregated by playerId (a traded goalie appears twice).
CLUB_STATS_URL = "https://api-web.nhle.com/v1/club-stats/{team}/{season}/2"
STANDINGS_URL = "https://api-web.nhle.com/v1/standings/now"


def _get_web(url: str):
    """GET with backoff: the web API answers bursts with 429. None on 404."""
    import time as _t
    last = None
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=15)
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                _t.sleep(2.0 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            _t.sleep(1.0 + attempt)
    raise RuntimeError(f"{url}: {last or '429 Too Many Requests'}")


def _team_abbrevs() -> list:
    out = []
    for t in (_get_web(STANDINGS_URL) or {}).get("standings", []) or []:
        a = (t.get("teamAbbrev") or {}).get("default")
        if a and a not in out:
            out.append(a)
    return out


def _club_summary(season_id: str) -> Tuple[list, int]:
    """Same row shape as the stats REST summary, built from club stats.
    Returns (rows, number of teams that failed)."""
    from concurrent.futures import ThreadPoolExecutor
    teams = _team_abbrevs()

    def one(team):
        try:
            j = _get_web(CLUB_STATS_URL.format(team=team, season=season_id))
        except Exception:
            return None
        return (j or {}).get("goalies", []) or []   # 404: team did not exist then

    with ThreadPoolExecutor(max_workers=3) as ex:
        results = list(ex.map(one, teams))
    failed = sum(1 for x in results if x is None)
    if failed:
        logger.warning(f"NHL club stats {season_id}: {failed}/{len(teams)} teams unavailable")
    by_id: Dict[Any, Dict[str, Any]] = {}
    for goalies in results:
        for g in goalies or []:
            pid = g.get("playerId")
            name = " ".join(x for x in ((g.get("firstName") or {}).get("default"),
                                        (g.get("lastName") or {}).get("default")) if x)
            row = by_id.setdefault(pid, {"playerId": pid, "goalieFullName": name,
                                         "shotsAgainst": 0, "saves": 0, "gamesStarted": 0})
            for k in ("shotsAgainst", "saves", "gamesStarted"):
                row[k] += int(g.get(k) or 0)
    return list(by_id.values()), failed


# A finished season never changes, so its club-stats table is fetched once and
# kept (committed with the rest of state/ by the morning run).
_PRIOR_PATH = "state/nhl_goalie_prior_seasons.json"


def _stored_prior(season_id: str) -> list:
    try:
        import json as _json
        with open(_PRIOR_PATH, encoding="utf-8") as fh:
            return (_json.load(fh) or {}).get(season_id) or []
    except Exception:
        return []


def _store_prior(season_id: str, rows: list) -> None:
    try:
        import json as _json
        try:
            with open(_PRIOR_PATH, encoding="utf-8") as fh:
                data = _json.load(fh) or {}
        except Exception:
            data = {}
        data[season_id] = rows
        with open(_PRIOR_PATH, "w", encoding="utf-8") as fh:
            _json.dump(data, fh, indent=1, sort_keys=True)
    except Exception as e:
        logger.debug(f"NHL goalie prior not stored: {e}")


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
        logger.info(f"NHL goalie summary {season_id} unavailable ({e}); using club stats")
    if not rows:
        try:
            cur_id, _ = _season_ids(_date.today())
            finished = season_id < cur_id
            rows = _stored_prior(season_id) if finished else []
            if not rows:
                rows, failed = _club_summary(season_id)
                if finished and rows and not failed:
                    _store_prior(season_id, rows)
        except Exception as e:
            logger.warning(f"NHL goalie stats {season_id} unavailable from both sources: {e}")
            rows = []
        if not rows:
            logger.warning(f"NHL goalie stats {season_id}: no rows — goalie adjustment is OFF")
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
