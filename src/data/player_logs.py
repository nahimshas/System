"""Per-player game logs from ESPN — the real sample behind every prop hit rate.

⚠️ WHY THIS MODULE EXISTS (Dec 1 2026). The props model used to source its
inputs from ESPN's **top-25 leaderboard**, which is not just a thin sample but
a *selected* one, and it returned no games-played count at all — so the model
never knew its own sample size (the `1` and `40` defaults in the old code were
fabrications). This module reads the per-player game log instead: one row per
game actually played, with the date, so a hit rate has a real denominator and
a verifiable recency.

Three things it guarantees that the leaderboard path could not:

  • `n` is the number of games the player actually played (DNPs are simply
    absent from the log, which is the correct exclusion).
  • Every value carries its `gameDate`, so a stale log is detectable rather
    than silently producing a hit rate that is missing the latest game. A
    missing recent game is how 18/18 was published when the truth was 18/19.
  • Column lookup is PER PLAYER, by name, against that player's own `names`
    array. ⚠️ This is load-bearing for NFL, where the columns depend on
    position: a QB's log has `passingYards`/`passingTouchdowns` and a
    receiver's has `receptions`/`receivingYards`. A fixed column index would
    silently read the wrong statistic.

Sport paths are imported from ESPN_SPORT_PATHS, never re-declared — a second
hand-written sport map is this repo's single most repeated bug.
"""
from __future__ import annotations

import json
import logging
import urllib.request
import urllib.error
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.data.outcome_checker import ESPN_SPORT_PATHS

logger = logging.getLogger(__name__)

_UA = {"User-Agent": "Mozilla/5.0 (compatible; sports-betting-system/1.0)"}
_TIMEOUT = 20

#: Our prop stat key -> the ESPN game-log column(s) that carry it.
#: Several keys map to a TUPLE, which is SUMMED: an NFL "touchdowns" market
#: counts a receiver's receiving TDs plus any rushing TDs, and the two live in
#: separate columns. Verified live Dec 1 2026 against real logs for all four
#: leagues (NBA Jarrett Allen, NHL Mason Appleton, NFL Justin Fields + Cyrus
#: Allen). This is a PROPERTY map (stat -> column), not a list of which sports
#: we handle, so it is safe to write out; the sports themselves come from
#: ESPN_SPORT_PATHS.
STAT_COLUMNS: Dict[str, Dict[str, Any]] = {
    "NBA": {
        "points":   "points",
        "rebounds": "totalRebounds",
        "assists":  "assists",
        "threes":   "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
        "steals":   "steals",
        "blocks":   "blocks",
    },
    "NHL": {
        "goals":   "goals",
        "assists": "assists",
        "points":  "points",
        "shots":   "shotsTotal",
        "saves":   "saves",          # goalie log column (verified Dec 1 2026)
    },
    "NFL": {
        "passing_yards":    "passingYards",
        "passing_tds":      "passingTouchdowns",
        "completions":      "completions",
        "receptions":       "receptions",
        "receiving_yards":  "receivingYards",
        "rushing_yards":    "rushingYards",
        # Carries / touches (Dec 10 2026): never a Kalshi prop. They are the
        # CHUNKS yardage arrives in, read by the card's live hit chance
        # (prop_matchup.YARDAGE_UNITS). Column names verified on a live log.
        "rushing_attempts": "rushingAttempts",
        "touches":          ("rushingAttempts", "receptions"),
        # Kalshi KXNFLRRYDS: "rushing and receiving yards combined".
        "rush_rec_yards":   ("rushingYards", "receivingYards"),
        # ⚠️ NOT passingTouchdowns. Kalshi KXNFLTD resolves on whether the
        # player SCORES ("If <player> scores at least 1+ touchdowns"); a
        # passing TD is scored by the receiver. Counting it made a QB's
        # "1+ TD" history read ~90% when his scoring rate is a fraction of
        # that — and QBs ARE listed (Mahomes, Allen, Goff, ... on Dec 1 2026).
        # Return TDs count on Kalshi but ESPN's game log has no column for
        # them; they are rare enough that the history omits them, while the
        # grader (box score) includes them.
        "touchdowns":       ("receivingTouchdowns", "rushingTouchdowns"),
        "interceptions":    "interceptions",
    },
    # ⚠️ MLB columns are NOT live-verified: every MLB prop series returned zero
    # open events on Dec 1 2026 (out of season until ~late March). The names
    # below follow ESPN's documented baseball game-log schema. If they are
    # wrong the lookup simply finds nothing and MLB produces no props, which
    # fails CLOSED rather than inventing a hit rate — but re-verify against a
    # live log on the first day of the season before trusting MLB output.
    "MLB": {
        "hits":        "hits",
        "strikeouts":  "strikeouts",
        "home_runs":   "homeRuns",
        "total_bases": "totalBases",
        "rbi":         "RBIs",
        "runs":        "runs",
    },
}


def _dd_categories(v: Dict[str, float]) -> Optional[float]:
    """How many of points/rebounds/assists/steals/blocks reached 10.

    A double-double is this count >= 2, so Kalshi's KXNBA2D ("records a
    double double") is priced as the rung "2+" on this count. Using the COUNT
    rather than a 0/1 flag gives the live bar real progress (0 -> 1 -> 2) and
    lets the ordinary rung rule grade it — no special case anywhere.
    """
    keys = ("points", "rebounds", "assists", "steals", "blocks")
    if not all(k in v for k in keys):
        return None
    return float(sum(1 for k in keys if v[k] >= 10))


#: Stats computed from other columns of the same game, after they are read.
DERIVED_STATS: Dict[str, Dict[str, Any]] = {
    "NBA": {"dd_categories": _dd_categories},
}

#: Half-open caches, per process run. Rosters and logs are both hit many times
#: per run (one ladder has dozens of rungs for the same player), and a cache
#: miss is a network round trip.
_roster_cache: Dict[Tuple[str, str], Dict[str, str]] = {}
_log_cache: Dict[Tuple[str, str], Optional["PlayerLog"]] = {}
_slate_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
#: (sport, athlete_id) -> ESPN position abbreviation / team id, filled by roster().
_pos_cache: Dict[Tuple[str, str], str] = {}
_jersey_cache: Dict[Tuple[str, str], str] = {}   # card display only
_team_of: Dict[Tuple[str, str], str] = {}
_league_logs_cache: Dict[str, List["PlayerLog"]] = {}


class PlayerLog:
    """One player's game-by-game values, newest first, with dates."""

    __slots__ = ("athlete_id", "sport", "values", "dates", "games")

    def __init__(self, athlete_id: str, sport: str,
                 values: Dict[str, List[float]], dates: List[str],
                 games: Optional[List[Dict[str, Any]]] = None):
        self.athlete_id = athlete_id
        self.sport = sport
        self.values = values
        self.dates = dates
        # Per-game context, newest first, one dict per game row: date,
        # opp_id, home, team_score, opp_score, minutes, and that game's stat
        # values under "vals". Added Dec 2 2026 for the matchup features
        # (src/models/prop_matchup.py). `values`/`dates` are unchanged so the
        # hit-rate path reads exactly what it read before.
        self.games = games or []

    @property
    def games_played(self) -> int:
        return len(self.dates)

    @property
    def last_game_date(self) -> Optional[str]:
        """ISO date (YYYY-MM-DD) of the most recent game in the log."""
        return max(self.dates) if self.dates else None

    def series(self, stat: str) -> List[float]:
        return self.values.get(stat) or []

    def hits(self, stat: str, threshold: float, side: str) -> Tuple[int, int]:
        """(hits, n) for `stat >= threshold` (side 'yes') or `< ` (side 'no')."""
        vals = self.series(stat)
        n = len(vals)
        if side == "no":
            return sum(1 for v in vals if v < threshold), n
        return sum(1 for v in vals if v >= threshold), n


def _get_json(url: str) -> Optional[Dict]:
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            return json.loads(r.read())
    except Exception as e:
        logger.debug(f"player_logs GET failed [{url}]: {e}")
        return None


def espn_path(sport: str) -> Optional[str]:
    return ESPN_SPORT_PATHS.get(sport.upper())


def _iso_day(s: str) -> str:
    """'2026-11-29T20:30:00.000+00:00' -> '2026-11-29'. Best-effort."""
    return str(s or "")[:10]


# ---------------------------------------------------------------------------
# Rosters / slate
# ---------------------------------------------------------------------------

def slate(sport: str, game_date: str) -> Dict[str, Any]:
    """ESPN scoreboard for the sport, as {team_id: last_completed_or_today}.

    Returns {"team_ids": [...], "teams": {team_id: abbrev},
    "names": {team_id: display name}}. Used both to
    enumerate the rosters worth loading and to establish each team's most
    recent completed game for the freshness check.
    """
    key = (sport.upper(), game_date)
    if key in _slate_cache:
        return _slate_cache[key]
    path = espn_path(sport)
    out: Dict[str, Any] = {"team_ids": [], "teams": {}, "names": {}}
    if path:
        d = _get_json(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard")
        for ev in (d or {}).get("events") or []:
            try:
                for c in ev["competitions"][0]["competitors"]:
                    tid = str(c["team"]["id"])
                    out["team_ids"].append(tid)
                    out["teams"][tid] = c["team"].get("abbreviation") or ""
                    out["names"][tid] = (c["team"].get("displayName")
                                         or c["team"].get("name") or "")
            except Exception:
                continue
    _slate_cache[key] = out
    return out


from src.data.player_names import name_key, resolve as _resolve_name  # noqa: E402  (one canonical matcher)


def resolve_player(sport: str, game_date: str, name: Any,
                   team_ids: Optional[Iterable[str]] = None) -> Tuple[Optional[str], Optional[str], str]:
    """Kalshi/other-feed player name -> (espn athlete id, espn team id, tier).

    Searches only `team_ids` (the two teams in that game) when given, else the
    whole slate — a narrower pool is what makes the surname/fuzzy tiers safe.
    Tier is "exact" / "initial" / "surname" / "fuzzy", or "" when unmatched.
    See src/data/player_names.py for the rules.
    """
    tids = [str(t) for t in (team_ids or [])] or \
        [str(t) for t in slate(sport, game_date).get("team_ids") or []]
    pool: Dict[str, Tuple[str, str]] = {}
    for tid in tids:
        for nm, aid in roster(sport, tid).items():
            pool.setdefault(nm, (aid, tid))
    hit, tier = _resolve_name(name, pool.keys())
    if hit is None:
        return None, None, ""
    aid, tid = pool[hit]
    return aid, tid, tier


def roster(sport: str, team_id: str) -> Dict[str, str]:
    """{lowercased full name: espn athlete id} for one team."""
    key = (sport.upper(), str(team_id))
    if key in _roster_cache:
        return _roster_cache[key]
    path = espn_path(sport)
    out: Dict[str, str] = {}
    if path:
        d = _get_json(
            f"https://site.api.espn.com/apis/site/v2/sports/{path}/teams/{team_id}/roster")
        for grp in (d or {}).get("athletes") or []:
            items = grp.get("items") if isinstance(grp, dict) and "items" in grp else [grp]
            for a in items or []:
                if not isinstance(a, dict):
                    continue
                nm = name_key(a.get("fullName") or a.get("displayName") or "")
                aid = a.get("id")
                if nm and aid:
                    out[nm] = str(aid)
                    _pos_cache[(sport.upper(), str(aid))] = str(
                        (a.get("position") or {}).get("abbreviation") or "")
                    _team_of[(sport.upper(), str(aid))] = str(team_id)
                    if a.get("jersey"):
                        _jersey_cache[(sport.upper(), str(aid))] = str(a.get("jersey"))
    _roster_cache[key] = out
    return out


def slate_players(sport: str, game_date: str) -> Dict[str, str]:
    """{name: athlete_id} across every team playing on `game_date`."""
    names: Dict[str, str] = {}
    for tid in slate(sport, game_date).get("team_ids") or []:
        names.update(roster(sport, tid))
    return names


def slate_player_teams(sport: str, game_date: str) -> Dict[str, str]:
    """{name: espn team_id} across every team playing on `game_date`.

    ⚠️ Required for a correct freshness check. Comparing every player against
    the newest completed game ANYWHERE on the slate is far too strict: NBA
    teams do not all play on the same nights, so a player whose team last
    played Nov 29 is wrongly dropped the moment some other team plays Nov 30.
    Measured when that was the logic: 85 of 1,440 NBA candidates survived, and
    1 of 172 NFL. Each player must be judged against their OWN team's schedule.
    """
    out: Dict[str, str] = {}
    for tid in slate(sport, game_date).get("team_ids") or []:
        for nm in roster(sport, tid):
            out[nm] = str(tid)
    return out


# ---------------------------------------------------------------------------
# Game logs
# ---------------------------------------------------------------------------

#: Playing-time column per league, read by name like every other column.
#: NBA "minutes" is a number; NHL "timeOnIcePerGame" is "mm:ss". NFL has none.
_MINUTES_COLUMNS = ("minutes", "timeOnIcePerGame", "timeOnIce")


def _et_day(s: Any) -> Optional[str]:
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return None


def _parse_minutes(raw: Any) -> Optional[float]:
    s = str(raw or "").strip()
    if not s or s in ("-", "--"):
        return None
    try:
        if ":" in s:
            mm, ss = s.split(":", 1)
            return round(int(mm) + int(ss) / 60.0, 2)
        return float(s)
    except ValueError:
        return None


def _game_meta(meta: Dict[str, Any], stats: List[Any], idx: Dict[str, int],
               day: str, vals: Dict[str, float]) -> Dict[str, Any]:
    """Context for one logged game. Never raises — missing fields stay None."""
    out: Dict[str, Any] = {"date": day, "vals": dict(vals)}
    try:
        # ESPN event id (Dec 7 2026) — lets the card look up that game's box
        # score (starter flag). Display only.
        out["event_id"] = str(meta.get("id") or "") or None
        # `date` above is the UTC day (what freshness compares against, kept
        # as is). Rest days need the LOCAL (US Eastern) day: a 7pm ET tip is
        # already tomorrow in UTC, which made every player read as a
        # back-to-back on the first live run.
        out["date_et"] = _et_day(meta.get("gameDate")) or day
        at_vs = str(meta.get("atVs") or "")
        home = None if not at_vs else (at_vs != "@")
        out["home"] = home
        out["opp_id"] = str(((meta.get("opponent") or {}).get("id")) or "") or None
        # The team he played FOR in this game — differs from today's team
        # after a trade (Jalen Green: every game PHX, now on NO's roster).
        out["team_id"] = str(((meta.get("team") or {}).get("id")) or "") or None
        hs, as_ = meta.get("homeTeamScore"), meta.get("awayTeamScore")
        if hs not in (None, "") and as_ not in (None, "") and home is not None:
            hs, as_ = float(hs), float(as_)
            out["team_score"], out["opp_score"] = (hs, as_) if home else (as_, hs)
        for c in _MINUTES_COLUMNS:
            i = idx.get(c)
            if i is not None and i < len(stats):
                out["minutes"] = _parse_minutes(stats[i])
                break
    except Exception:
        pass
    return out


def game_log(sport: str, athlete_id: str,
             include_last_season: bool = True) -> Optional[PlayerLog]:
    """This player's per-game values for every stat we know how to read.

    `include_last_season` appends the previous regular season AFTER the
    current one when the current sample is thin. The spec's rule is to blend
    below 10 games; the blend happens in the caller, which knows `n`, but the
    extra rows are gathered here so only one request is made.
    """
    key = (sport.upper(), str(athlete_id))
    if key in _log_cache:
        return _log_cache[key]
    path = espn_path(sport)
    cols = STAT_COLUMNS.get(sport.upper()) or {}
    if not path or not cols:
        _log_cache[key] = None
        return None

    d = _get_json(f"https://site.web.api.espn.com/apis/common/v3/sports/{path}"
                  f"/athletes/{athlete_id}/gamelog")
    if not d:
        _log_cache[key] = None
        return None

    # ⚠️ Resolve columns by NAME against THIS player's own header array.
    # For NFL the array differs by position; a fixed index reads the wrong stat.
    idx = {n: i for i, n in enumerate(d.get("names") or [])}
    events_meta = d.get("events") or {}

    def _col_value(stats: List[Any], col: Any) -> Optional[float]:
        cols_ = col if isinstance(col, tuple) else (col,)
        total = None
        for c in cols_:
            i = idx.get(c)
            if i is None or i >= len(stats):
                continue
            raw = str(stats[i])
            # "4-10" (made-attempted) -> the MADE half, which is the stat.
            raw = raw.split("-")[0] if "-" in raw else raw
            try:
                v = float(raw)
            except ValueError:
                continue
            total = v if total is None else total + v
        return total

    # Newest season first in ESPN's payload; we keep that order and only take
    # regular season (postseason hit rates are a different population).
    rows: List[Tuple[str, Dict[str, float]]] = []
    game_meta: List[Dict[str, Any]] = []
    seasons_taken = 0
    for st in d.get("seasonTypes") or []:
        label = str(st.get("displayName", ""))
        if "regular" not in label.lower():
            continue
        seasons_taken += 1
        if seasons_taken > (2 if include_last_season else 1):
            break
        for cat in st.get("categories") or []:
            for e in cat.get("events") or []:
                stats = e.get("stats") or []
                meta = events_meta.get(str(e.get("eventId"))) or {}
                day = _iso_day(meta.get("gameDate"))
                vals: Dict[str, float] = {}
                for stat, col in cols.items():
                    v = _col_value(stats, col)
                    if v is not None:
                        vals[stat] = v
                for stat, fn in (DERIVED_STATS.get(sport.upper()) or {}).items():
                    try:
                        v = fn(vals)
                    except Exception:
                        v = None
                    if v is not None:
                        vals[stat] = v
                if vals:
                    rows.append((day, vals))
                    _gm = _game_meta(meta, stats, idx, day, vals)
                    _gm["season_idx"] = seasons_taken   # 1 = current season
                    game_meta.append(_gm)

    if not rows:
        _log_cache[key] = None
        return None

    values: Dict[str, List[float]] = {}
    dates: List[str] = []
    for day, vals in rows:
        dates.append(day)
        for stat, v in vals.items():
            values.setdefault(stat, []).append(v)

    log = PlayerLog(str(athlete_id), sport.upper(), values,
                    [d_ for d_ in dates if d_], game_meta)
    _log_cache[key] = log
    return log


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------

def team_last_completed(sport: str, team_id: str) -> Optional[str]:
    """ISO date of the team's most recent FINAL game, from ESPN's schedule."""
    path = espn_path(sport)
    if not path:
        return None
    d = _get_json(f"https://site.api.espn.com/apis/site/v2/sports/{path}"
                  f"/teams/{team_id}/schedule")
    best = None
    for ev in (d or {}).get("events") or []:
        try:
            comp = (ev.get("competitions") or [{}])[0]
            st = ((comp.get("status") or {}).get("type") or {})
            if not st.get("completed"):
                continue
            day = _iso_day(ev.get("date"))
            if day and (best is None or day > best):
                best = day
        except Exception:
            continue
    return best


def is_fresh(log: PlayerLog, team_last_game: Optional[str]) -> bool:
    """True when the log is not missing the team's most recent completed game.

    ⚠️ A log that lags by one game is the exact failure that published 18/18
    when the truth was 18/19. Where the team's last game is unknown we return
    True rather than dropping every candidate — fail OPEN here, because the
    alternative is an empty card every time ESPN's schedule endpoint hiccups,
    and an alert that fires every day is one nobody reads.
    """
    if not team_last_game:
        return True
    last = log.last_game_date
    if not last:
        return False
    return last >= team_last_game


# ---------------------------------------------------------------------------
# Positions + league-wide logs (Dec 2 2026, for position-specific opponent
# factors in src/models/prop_matchup.py)
# ---------------------------------------------------------------------------

#: ESPN position abbreviation -> the group an opponent factor is measured for.
#: A PROPERTY map per league. Positions mapped to None are never fetched for
#: the league-wide sample (no prop is ever written on an offensive lineman).
POSITION_GROUPS: Dict[str, Dict[str, Optional[str]]] = {
    "NBA": {"G": "G", "PG": "G", "SG": "G", "F": "F", "SF": "F", "PF": "F", "C": "C"},
    "NHL": {"C": "F", "LW": "F", "RW": "F", "F": "F", "D": "D", "G": "G"},
    "NFL": {"QB": "QB", "RB": "RB", "FB": "RB", "WR": "WR", "TE": "TE"},
    "MLB": {"SP": "P", "RP": "P", "P": "P", "C": "H", "1B": "H", "2B": "H",
            "3B": "H", "SS": "H", "LF": "H", "CF": "H", "RF": "H", "DH": "H",
            "OF": "H", "IF": "H"},
}


def position(sport: str, athlete_id: str) -> Optional[str]:
    """ESPN position abbreviation, once that player's roster has been read."""
    return _pos_cache.get((sport.upper(), str(athlete_id))) or None


def jersey(sport: str, athlete_id: str) -> Optional[str]:
    """Jersey number from the ESPN roster (card display only, Dec 4 2026)."""
    return _jersey_cache.get((sport.upper(), str(athlete_id))) or None


def position_group(sport: str, athlete_id: str) -> Optional[str]:
    pos = position(sport, athlete_id)
    return (POSITION_GROUPS.get(sport.upper()) or {}).get(pos or "")


def league_team_ids(sport: str) -> List[str]:
    path = espn_path(sport)
    if not path:
        return []
    d = _get_json(f"https://site.api.espn.com/apis/site/v2/sports/{path}/teams")
    out: List[str] = []
    try:
        for t in d["sports"][0]["leagues"][0]["teams"]:
            tid = (t.get("team") or {}).get("id")
            if tid:
                out.append(str(tid))
    except Exception:
        pass
    return out


def league_logs(sport: str, workers: int = 8) -> List[Tuple["PlayerLog", Optional[str]]]:
    """(log, position group) for every relevant player in the league, cached per run.

    ⚠️ WHY LEAGUE-WIDE. Opponent factors were first built from tonight's
    slate only (~130 NBA players). Split by position that leaves ~15
    center-games per opponent — too few to read. The whole league roughly
    triples it. Fetched in parallel; ~450 NBA / ~700 NHL / ~500 NFL logs.
    Fails open to whatever was fetched — a partial sample is still a sample,
    and the caller falls back to tonight's logs if this returns nothing.
    """
    sp = sport.upper()
    if sp in _league_logs_cache:
        return _league_logs_cache[sp]
    groups = POSITION_GROUPS.get(sp) or {}
    ids: List[Tuple[str, Optional[str]]] = []
    try:
        for tid in league_team_ids(sp):
            for _nm, aid in roster(sp, tid).items():
                g = groups.get(position(sp, aid) or "")
                if g is not None:
                    ids.append((aid, g))
    except Exception as e:
        logger.warning(f"{sp} league rosters failed: {e}")
    out: List[Tuple[PlayerLog, Optional[str]]] = []
    if ids:
        from concurrent.futures import ThreadPoolExecutor
        def _one(item):
            aid, g = item
            try:
                return game_log(sp, aid), g
            except Exception:
                return None, g
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for log, g in ex.map(_one, ids):
                if log is not None:
                    out.append((log, g))
    logger.info(f"{sp} league-wide logs: {len(out)} of {len(ids)} players")
    _league_logs_cache[sp] = out
    return out


def clear_caches() -> None:
    """Drop per-run caches (tests, or a long-lived process)."""
    _roster_cache.clear()
    _log_cache.clear()
    _pos_cache.clear()
    _jersey_cache.clear()
    _team_of.clear()
    _league_logs_cache.clear()
    _slate_cache.clear()
