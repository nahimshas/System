"""
Fetch actual player stats from ESPN box scores to settle prop model accuracy.
Used by outcome_checker.check_and_settle_props() — called once per daily run
to close out yesterday's prop projections as HIT or MISS vs model line.
"""
import logging
import requests
from datetime import date
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"

# Map prop_type strings → ESPN NBA box score stat key
# ESPN uses lowercase full words (confirmed from live API): "points", "rebounds", "assists"
# Threes are returned as a combined "made-attempted" string (e.g. "3-5") under the
# combined key — _get_nba_player_stat handles the split to extract the made count.
NBA_STAT_KEY = {
    "Points Over":   "points",
    "Rebounds Over": "rebounds",
    "Assists Over":  "assists",
    "Steals Over":   "steals",
    "Blocks Over":   "blocks",
    "Threes Over":   "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
    # Graded as a COUNT of double-digit categories against rung 2 — see
    # _nba_dd_categories. The key is a marker, not an ESPN column.
    "Double Double": "__dd_categories__",
}

_DD_KEYS = ("points", "rebounds", "assists", "steals", "blocks")


def _nba_dd_categories(summary: Dict, player_name: str) -> Optional[float]:
    """How many of the five DD categories reached 10 (None = not in box)."""
    vals = [_get_nba_player_stat(summary, player_name, k) for k in _DD_KEYS]
    if all(v is None for v in vals):
        return None
    return float(sum(1 for v in vals if v is not None and v >= 10))

# ESPN MLB pitching group has no name — detect by pitching-specific keys
MLB_PITCHING_MARKERS = {"ERA", "fullInnings.partInnings", "earnedRuns"}
# Strikeout key name in the pitching group
MLB_K_KEYS = ["strikeouts", "K", "SO", "Strikeouts"]


# ---------------------------------------------------------------------------
# ESPN helpers
# ---------------------------------------------------------------------------

def _get_scoreboard(sport_path: str, game_date: date) -> List[Dict]:
    url = f"{ESPN_BASE}/{sport_path}/scoreboard"
    try:
        r = requests.get(url, params={"dates": game_date.strftime("%Y%m%d")}, timeout=15)
        r.raise_for_status()
        return r.json().get("events", [])
    except Exception as e:
        logger.error(f"ESPN scoreboard fetch failed ({sport_path}, {game_date}): {e}")
        return []


def _get_summary(sport_path: str, event_id: str) -> Dict:
    url = f"{ESPN_BASE}/{sport_path}/summary"
    try:
        r = requests.get(url, params={"event": event_id}, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        logger.error(f"ESPN summary fetch failed (event {event_id}): {e}")
        return {}


def _is_completed(summary: Dict) -> bool:
    """Return True only if the game is fully final."""
    try:
        comp = summary.get("header", {}).get("competitions", [{}])[0]
        return comp.get("status", {}).get("type", {}).get("completed", False)
    except (IndexError, AttributeError):
        return False


def _name_match(a: str, b: str) -> bool:
    """Pairwise fallback: exact canonical key, or same surname + first initial.

    ⚠️ The old version also accepted ANY shared surname or substring, so
    "Jaylin Williams" could be graded on Jalen Williams' box score (same team).
    Box-score lookups now go through _box_target(), which resolves against
    everyone in that box score and refuses ambiguous names.
    """
    from src.data.player_names import same_player
    return same_player(a, b)


def _box_names(summary: Dict) -> list:
    names = []
    for team_data in summary.get("boxscore", {}).get("players", []):
        for stat_group in team_data.get("statistics", []):
            for athlete_entry in stat_group.get("athletes", []):
                # ESPN lists scratched / coach's-decision players in the box
                # with didNotPlay=True and no stats. They must grade as DNP,
                # never as a 0 — and must not be in the pool at all.
                if athlete_entry.get("didNotPlay"):
                    continue
                nm = athlete_entry.get("athlete", {}).get("displayName", "")
                if nm and nm not in names:
                    names.append(nm)
    return names


def _box_target(summary: Dict, player_name: str) -> Optional[str]:
    """The box score's own spelling of `player_name`, or None.

    Matched against EVERYONE who appears in this box score via
    player_names.resolve (accents, Jr/II, nicknames, transliteration), so an
    ambiguous name returns None (graded as not found) rather than borrowing a
    teammate's stats.
    """
    from src.data.player_names import resolve
    hit, tier = resolve(player_name, _box_names(summary))
    if hit is not None and tier not in ("exact",):
        logger.info(f"prop grading: '{player_name}' matched box-score '{hit}' ({tier})")
    return hit


# Sports whose box score lists a player ONLY once he records something, so
# "absent from the box" cannot by itself mean "did not play". A property of
# ESPN's box shape, not a list of sports we handle. NBA/NHL list every dressed
# player (a scratch is absent or didNotPlay), so they never need this.
BOX_LISTS_ONLY_INVOLVED = {"NFL"}


def _inactive_names(summary: Dict) -> Optional[List[str]]:
    """The game-day inactive list from the summary's `injuries` block.

    ESPN publishes each team's inactives ~90 minutes before kickoff, tagged
    details.fantasyStatus = INACTIVE (healthy scratches show as "Coach's
    Decision"). Returns None unless EVERY team in the box score has published
    one (an NFL team always has several inactives), so a missing or partial
    list can never turn a scratch into a 0.
    """
    teams = len(summary.get("boxscore", {}).get("players", []) or [])
    blocks = summary.get("injuries") or []
    published, names = 0, []
    for blk in blocks:
        team_has = False
        for inj in blk.get("injuries", []) or []:
            fs = ((inj.get("details") or {}).get("fantasyStatus") or {})
            inactive = str(fs.get("abbreviation", "")).upper() == "INACTIVE"
            out = str(inj.get("status", "")).lower() == "out"
            if inactive:
                team_has = True
            if inactive or out:
                nm = (inj.get("athlete") or {}).get("displayName", "")
                if nm:
                    names.append(nm)
        if team_has:
            published += 1
    if teams == 0 or published < teams:
        return None
    return names


# ESPN roster groups that make up the 53-man roster. The other groups are
# injuredReserveOrOut and practiceSquad: neither can dress without a move.
_ROSTER_ACTIVE_GROUPS = {"offense", "defense", "specialteam"}
_ROSTER_CACHE: Dict[str, List[str]] = {}


def _active_roster(sport_path: str, team_id: str) -> List[str]:
    key = f"{sport_path}|{team_id}"
    if key in _ROSTER_CACHE:
        return _ROSTER_CACHE[key]
    names: List[str] = []
    try:
        r = requests.get(f"{ESPN_BASE}/{sport_path}/teams/{team_id}/roster", timeout=15)
        r.raise_for_status()
        for grp in r.json().get("athletes", []) or []:
            if str(grp.get("position", "")).lower() not in _ROSTER_ACTIVE_GROUPS:
                continue
            for a in grp.get("items", []) or []:
                nm = a.get("displayName") or a.get("fullName") or ""
                if nm:
                    names.append(nm)
    except Exception as e:
        logger.warning(f"roster fetch failed ({sport_path} team {team_id}): {e}")
        names = []
    _ROSTER_CACHE[key] = names
    return names


def _dressed_with_zero(summary: Dict, player_name: str,
                       sport_path: str = "football/nfl") -> bool:
    """True when a player absent from an NFL box score was ACTIVE and simply
    recorded nothing (a real 0), False when he was inactive or we cannot tell
    (graded DNP = void, the conservative side: a void refunds, a wrong 0 would
    grade a refunded bet as a loss).

    Found Dec 3 2026: a receiver with no targets is in no box-score group at
    all, so he was indistinguishable from a scratch.
    """
    from src.data.player_names import resolve, name_key
    names = _inactive_names(summary)
    if names is None:
        return False
    hit, _tier = resolve(player_name, names)
    if hit is not None:
        return False
    # He must be on one of the two 53-man rosters. Without this a name that
    # merely failed to match ESPN's spelling (or a practice-squad / IR player)
    # would read "absent and not inactive" and grade 0 instead of void.
    roster: List[str] = []
    for t in summary.get("boxscore", {}).get("players", []) or []:
        tid = str((t.get("team") or {}).get("id", ""))
        if tid:
            roster += _active_roster(sport_path, tid)
    on_roster, _t = resolve(player_name, roster)
    if on_roster is None:
        return False
    # Ambiguous resolve returns None: any inactive sharing his surname -> void.
    surname = (name_key(player_name).split() or [""])[-1]
    if surname and any((name_key(n).split() or [""])[-1] == surname for n in names):
        return False
    return True


def _find_event_id(events: List[Dict], team: str, opponent: str) -> Optional[str]:
    """Return the ESPN event ID for the game between team and opponent."""
    team_l = team.lower()
    opp_l  = opponent.lower()
    for event in events:
        comps = event.get("competitions", [{}])
        if not comps:
            continue
        competitors = comps[0].get("competitors", [])
        all_names = []
        for c in competitors:
            t = c.get("team", {})
            all_names += [
                t.get("displayName", "").lower(),
                t.get("shortDisplayName", "").lower(),
                t.get("abbreviation", "").lower(),
                t.get("name", "").lower(),
            ]
        team_found = any(team_l in n or n in team_l for n in all_names if n)
        opp_found  = any(opp_l  in n or n in opp_l  for n in all_names if n)
        if team_found and opp_found:
            return event.get("id")
    return None


# ---------------------------------------------------------------------------
# Stat extraction
# ---------------------------------------------------------------------------

def _get_nba_player_stat(summary: Dict, player_name: str, stat_key: str) -> Optional[float]:
    """
    Walk the NBA box score and return a single player's stat value.
    stat_key: 'points', 'rebounds', 'assists', or the combined
    'threePointFieldGoalsMade-threePointFieldGoalsAttempted' (returns made count).
    """
    target = _box_target(summary, player_name)
    if target is None:
        return None
    for team_data in summary.get("boxscore", {}).get("players", []):
        for stat_group in team_data.get("statistics", []):
            keys = stat_group.get("keys", [])
            if stat_key not in keys:
                continue
            idx = keys.index(stat_key)
            for athlete_entry in stat_group.get("athletes", []):
                name = athlete_entry.get("athlete", {}).get("displayName", "")
                if name == target:
                    stats = athlete_entry.get("stats", [])
                    if idx < len(stats):
                        try:
                            val_str = str(stats[idx])
                            # ESPN returns combined "made-attempted" strings for some
                            # stats (e.g. "3-5" for threes) — extract the made count.
                            if "-" in val_str and not val_str.startswith("-"):
                                val_str = val_str.split("-")[0]
                            return float(val_str)
                        except (ValueError, TypeError):
                            pass
    return None


#: prop_type -> ESPN box-score key(s). A TUPLE is SUMMED.
#:
#: ⚠️ Verified live Dec 1 2026 against completed games, and two of these are
#: NOT single keys:
#:   • NHL has NO `points` key in the box score at all — points is
#:     goals + assists, so a single-key lookup returns None and the prop
#:     silently never settles.
#:   • NFL touchdowns live in THREE SEPARATE stat groups (receiving, rushing,
#:     passing), so the sum must walk every group, not just the first one
#:     containing a match.
#: Both are the shape where a lookup that "looks right" grades nothing.
def _espn_paths_by_sport() -> Dict[str, str]:
    """Sport -> ESPN path, DERIVED from the single canonical table.

    ⚠️ Not re-declared here. A second hand-written sport->path map is the
    exact shape that has silently broken five surfaces in this repo; the
    import is safe because outcome_checker imports this module lazily, inside
    a function, so there is no cycle.
    """
    try:
        from src.data.outcome_checker import ESPN_SPORT_PATHS
        return dict(ESPN_SPORT_PATHS)
    except Exception:
        return {}


ESPN_PATHS_BY_SPORT: Dict[str, str] = _espn_paths_by_sport()


NHL_STAT_KEY = {
    "Goals Over":   "goals",
    "Assists Over": "assists",
    "Points Over":  ("goals", "assists"),
    "Shots Over":   "shotsTotal",
    "Saves Over":   "saves",
}

NFL_STAT_KEY = {
    "Passing Yards Over":   "passingYards",
    "Passing TDs Over":     "passingTouchdowns",
    "Receptions Over":      "receptions",
    "Receiving Yards Over": "receivingYards",
    "Rushing Yards Over":   "rushingYards",
    "Rush + Rec Yards Over": ("rushingYards", "receivingYards"),
    # Kalshi pays on touchdowns the player SCORES — a passing TD belongs to
    # the receiver, so it is excluded; return TDs are scored and included.
    "Touchdowns Over":      ("receivingTouchdowns", "rushingTouchdowns",
                             "kickReturnTouchdowns", "puntReturnTouchdowns"),
    "Interceptions Over":   "interceptions",
}


def _get_player_stat_sum(summary: Dict, player_name: str, stat_key) -> Optional[float]:
    """A player's stat from any ESPN box score, summing across keys/groups.

    Generalises _get_nba_player_stat: it walks EVERY statistics group rather
    than returning at the first group that holds the key, because an NFL
    player's touchdowns are split across the receiving, rushing and passing
    groups. Each key name is counted ONCE even if several groups expose it
    (`interceptions` appears under both `passing` and `interceptions`), so a
    stat cannot be double counted.

    Returns None when the player is absent from the box score entirely, which
    the caller treats as a confirmed DNP — distinct from a real 0. Present in
    the box but missing from this stat's group = 0.
    """
    keys = stat_key if isinstance(stat_key, tuple) else (stat_key,)
    target = _box_target(summary, player_name)
    if target is None:
        return None
    found: Dict[str, float] = {}
    for team_data in summary.get("boxscore", {}).get("players", []):
        for stat_group in team_data.get("statistics", []):
            gkeys = stat_group.get("keys", []) or []
            for want in keys:
                if want in found or want not in gkeys:
                    continue
                idx = gkeys.index(want)
                for athlete_entry in stat_group.get("athletes", []):
                    nm = athlete_entry.get("athlete", {}).get("displayName", "")
                    if nm != target:
                        continue
                    stats = athlete_entry.get("stats", []) or []
                    if idx >= len(stats):
                        continue
                    raw = str(stats[idx])
                    if "-" in raw and not raw.startswith("-"):
                        raw = raw.split("-")[0]
                    if "/" in raw:
                        raw = raw.split("/")[0]
                    try:
                        found[want] = float(raw)
                    except (ValueError, TypeError):
                        pass
                    break
    if not found:
        # In the box (target resolved from EVERY group, didNotPlay excluded)
        # but no row in this stat's group: ESPN lists an NFL player under
        # "receiving" only once he is targeted, under "rushing" only once he
        # carries. That is a real 0, not a DNP (found live Dec 3 2026: an
        # "under 4 receptions" with 0 catches would have graded DNP, not WON).
        return 0.0
    return float(sum(found.values()))


def _get_mlb_batter_hits(summary: Dict, batter_name: str) -> Optional[float]:
    """
    Extract a batter's hit count from a MLB game summary.
    Finds the batting stat group (has 'hits' key but NOT pitching markers).
    """
    row = _get_mlb_batter_row(summary, batter_name)
    if row is None:
        return None
    return row.get("hits")


def _get_mlb_batter_row(summary: Dict, batter_name: str) -> Optional[Dict]:
    """
    Return a dict of batting stats for a named batter.
    Keys: hits, runs, homeRuns, rbi, doubles, triples (whatever ESPN provides).
    Returns None if the batter is not found.
    """
    BATTING_KEYS = ["hits", "runs", "homeRuns", "rbi", "doubles", "triples", "atBats"]
    target = _box_target(summary, batter_name)
    if target is None:
        return None
    for team_data in summary.get("boxscore", {}).get("players", []):
        for stat_group in team_data.get("statistics", []):
            keys = stat_group.get("keys", [])
            if "hits" not in keys:
                continue
            # Skip the pitching group (also has a "hits" = hits allowed key)
            if any(m in keys for m in MLB_PITCHING_MARKERS):
                continue
            for athlete_entry in stat_group.get("athletes", []):
                name = athlete_entry.get("athlete", {}).get("displayName", "")
                if name != target:
                    continue
                stats = athlete_entry.get("stats", [])
                row: Dict = {}
                for k in BATTING_KEYS:
                    if k in keys:
                        idx = keys.index(k)
                        if idx < len(stats):
                            try:
                                row[k] = float(stats[idx])
                            except (ValueError, TypeError):
                                pass
                if row:
                    return row
    return None


def _get_mlb_batter_stat(summary: Dict, batter_name: str, prop_type: str) -> Optional[float]:
    """
    Compute the relevant actual stat for a MLB batter prop type.
    Supported: Hits Over, Total Bases Over, HRR Over, Home Runs Over.
    """
    row = _get_mlb_batter_row(summary, batter_name)
    if row is None:
        return None
    if prop_type in ("Hits Over", "Hits Over (1+)"):
        return row.get("hits")
    if prop_type == "Total Bases Over":
        h  = row.get("hits",     0.0)
        d  = row.get("doubles",  0.0)
        tr = row.get("triples",  0.0)
        hr = row.get("homeRuns", 0.0)
        # TB = singles + 2×2B + 3×3B + 4×HR
        return (h - d - tr - hr) + 2*d + 3*tr + 4*hr
    if prop_type == "HRR Over":
        return row.get("hits", 0.0) + row.get("runs", 0.0) + row.get("rbi", 0.0)
    if prop_type == "Home Runs Over":
        return row.get("homeRuns")
    return None


def _get_mlb_pitcher_ks(summary: Dict, pitcher_name: str) -> Optional[float]:
    """
    Walk the MLB box score and return a pitcher's strikeout total.
    ESPN returns an empty group name, so we detect pitching groups by
    checking whether pitching-specific keys (ERA, fullInnings.partInnings)
    are present rather than relying on the group name.
    """
    target = _box_target(summary, pitcher_name)
    if target is None:
        return None
    for team_data in summary.get("boxscore", {}).get("players", []):
        for stat_group in team_data.get("statistics", []):
            keys = stat_group.get("keys", [])
            # Detect pitching group by content, not name (ESPN name is empty)
            if not any(m in keys for m in MLB_PITCHING_MARKERS):
                continue
            k_key = next((k for k in MLB_K_KEYS if k in keys), None)
            if k_key is None:
                continue
            idx = keys.index(k_key)
            for athlete_entry in stat_group.get("athletes", []):
                name = athlete_entry.get("athlete", {}).get("displayName", "")
                if name == target:
                    stats = athlete_entry.get("stats", [])
                    if idx < len(stats):
                        try:
                            return float(stats[idx])
                        except (ValueError, TypeError):
                            pass
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def check_prop_outcomes(props: List[Dict], game_date: date) -> List[Dict]:
    """
    For each prop, fetch the ESPN box score and compare actual stat to model_line.
    Skips team-level placeholder props (e.g. "LAD top-order batters").
    Returns a list of settled prop records (only fully completed games).
    """
    nba_events: Optional[List[Dict]] = None
    mlb_events: Optional[List[Dict]] = None
    # One scoreboard per sport for the generic (NHL/NFL) branch.
    _generic_events: Dict[str, Optional[List[Dict]]] = {}
    summary_cache: Dict[str, Dict] = {}

    results: List[Dict] = []

    for prop in props:
        sport      = prop.get("sport", "").upper()
        player     = prop.get("player", "")
        team       = prop.get("team", "")
        opponent   = prop.get("opponent", "")
        prop_type  = prop.get("prop_type", "")
        model_line = float(prop.get("model_line", 0.0))
        confidence = prop.get("confidence", "MEDIUM")

        # Skip team-level placeholder props (Hits Over 1+ use team string, not a player name)
        if not player or any(w in player.lower() for w in ("batters", "lineup", "top-order")):
            continue

        actual_stat: Optional[float] = None
        # Tracks whether we reached a completed box score for this prop's game.
        # True  → game was found AND final → missing stat = confirmed DNP
        # False → game not found or not yet final → don't write a DNP record
        game_found_and_final = False

        # ── NBA ──────────────────────────────────────────────────────────────
        if sport == "NBA":
            stat_key = NBA_STAT_KEY.get(prop_type)
            if not stat_key:
                logger.warning(f"Unknown NBA prop_type '{prop_type}' — add to NBA_STAT_KEY to enable settlement")
                continue
            if nba_events is None:
                nba_events = _get_scoreboard("basketball/nba", game_date)
            event_id = _find_event_id(nba_events, team, opponent)
            if not event_id:
                logger.debug(f"No NBA event found: {team} vs {opponent} on {game_date}")
                continue
            if event_id not in summary_cache:
                summary_cache[event_id] = _get_summary("basketball/nba", event_id)
            summary = summary_cache[event_id]
            if not _is_completed(summary):
                continue
            game_found_and_final = True
            actual_stat = (_nba_dd_categories(summary, player)
                           if stat_key == "__dd_categories__"
                           else _get_nba_player_stat(summary, player, stat_key))

        # ── NHL / NFL ────────────────────────────────────────────────────────
        # One branch for both: the box-score shape is identical, only the key
        # map differs. Added Dec 1 2026 with the hit-rate props. ⚠️ Without
        # this these props would be produced, displayed and NEVER graded —
        # which looks exactly like a sport that simply had no props.
        elif sport in ("NHL", "NFL"):
            _key_map = NHL_STAT_KEY if sport == "NHL" else NFL_STAT_KEY
            stat_key = _key_map.get(prop_type)
            if not stat_key:
                logger.warning(
                    f"Unknown {sport} prop_type '{prop_type}' — add it to "
                    f"{sport}_STAT_KEY to enable settlement")
                continue
            _path = ESPN_PATHS_BY_SPORT.get(sport)
            if not _path:
                continue
            if sport not in _generic_events:
                _generic_events[sport] = _get_scoreboard(_path, game_date)
            event_id = _find_event_id(_generic_events[sport], team, opponent)
            if not event_id:
                logger.debug(f"No {sport} event found: {team} vs {opponent} on {game_date}")
                continue
            if event_id not in summary_cache:
                summary_cache[event_id] = _get_summary(_path, event_id)
            summary = summary_cache[event_id]
            if not _is_completed(summary):
                continue
            game_found_and_final = True
            actual_stat = _get_player_stat_sum(summary, player, stat_key)
            if (actual_stat is None and sport in BOX_LISTS_ONLY_INVOLVED
                    and _dressed_with_zero(summary, player, _path)):
                logger.info(f"{player} ({prop_type}): not in box, not on the "
                            f"inactive list -> active with 0, not DNP")
                actual_stat = 0.0

        # ── MLB ───────────────────────────────────────────────────────────────
        elif sport == "MLB":
            MLB_BATTER_TYPES = {
                "Hits Over", "Hits Over (1+)",
                "Total Bases Over", "HRR Over", "Home Runs Over",
            }
            if prop_type not in ({"Strikeouts Over"} | MLB_BATTER_TYPES):
                continue
            if mlb_events is None:
                mlb_events = _get_scoreboard("baseball/mlb", game_date)
            event_id = _find_event_id(mlb_events, team, opponent)
            if not event_id:
                logger.debug(f"No MLB event found: {team} vs {opponent} on {game_date}")
                continue
            if event_id not in summary_cache:
                summary_cache[event_id] = _get_summary("baseball/mlb", event_id)
            summary = summary_cache[event_id]
            if not _is_completed(summary):
                continue
            game_found_and_final = True
            if prop_type == "Strikeouts Over":
                actual_stat = _get_mlb_pitcher_ks(summary, player)
            else:
                actual_stat = _get_mlb_batter_stat(summary, player, prop_type)

        if actual_stat is None:
            if game_found_and_final:
                # Confirmed DNP: game completed but player not in ESPN box score.
                # Write a record so the validator knows this was checked (not dropped),
                # but mark hit=None so accuracy stats exclude it.
                logger.info(f"DNP confirmed: {player} ({prop_type}) — not in ESPN box score")
                results.append({
                    "date":        game_date.isoformat(),
                    "sport":       sport,
                    "player":      player,
                    "team":        team,
                    "opponent":    opponent,
                    "prop_type":   prop_type,
                    "model_line":  model_line,
                    "actual_stat": None,
                    "hit":         None,   # excluded from accuracy stats
                    "dnp":         True,   # explicit marker for reporting
                    "confidence":  confidence,
                    # Carried on DNP rows as well (the bet still existed).
                    # Observed Dec 2 2026: the user's broker REFUNDED the full
                    # stake on a late-scratched player (Towns, $25) — a void,
                    # not the "fair price" settlement Kalshi's rules mention.
                    # DNP = no win, no loss, no P&L matches what was paid.
                    "side":         prop.get("side"),
                    "price":        prop.get("price"),
                    "hit_count":    prop.get("hit_count"),
                    "games_played": prop.get("games_played"),
                })
            else:
                logger.debug(f"Stat not found in box score: {player} ({prop_type})")
            continue

        # Hit = the BET won, which depends on which market produced it.
        #
        # ⚠️ TWO DIFFERENT SEMANTICS, and conflating them mis-grades silently.
        #
        #  • Sportsbook half-point line (legacy projection path): "Over 1.5"
        #    wins when actual > 1.5. Strict > so an exact tie on a whole
        #    number counts as a miss, the standard book rule.
        #
        #  • Kalshi LADDER RUNG (hit-rate path, `side` is set): the contract
        #    is "10+", i.e. P(stat >= 10), so YES wins at actual >= rung —
        #    NOT actual > rung. The legacy comparison is off by one for every
        #    rung ever graded, and a NO side wins when the stat stays UNDER,
        #    which the legacy rule gets backwards entirely rather than merely
        #    by one. This is the same class of error as the spread-sign bug:
        #    right by luck in some cases, inverted in others.
        market_line = float(prop.get("market_line", model_line))
        side = prop.get("side")
        if side:
            cleared = actual_stat >= market_line
            hit = cleared if str(side).lower() == "yes" else (not cleared)
        else:
            hit = actual_stat > market_line

        record = {
            "date":        game_date.isoformat(),
            "sport":       sport,
            "player":      player,
            "team":        team,
            "opponent":    opponent,
            "prop_type":   prop_type,
            "model_line":  model_line,
            "actual_stat": actual_stat,
            "hit":         hit,
            "confidence":  confidence,
            # ── What makes this an EXPERIMENT rather than a record of guesses ──
            # ⚠️ THE PRICE. 1,423 prop rows were graded between Apr and Nov 2026
            # and NONE stored what the market charged, so not one of them can
            # say whether we beat the market: a 55% hit rate is a loss at 60c
            # and a win at 45c. Without these fields the whole exercise yields
            # an accuracy number and no verdict. A prop feature only has
            # history from the day it is written down — there is no backfill.
            "side":              side,
            "market_line":       market_line,
            "price":             prop.get("price"),
            "mid_price":         prop.get("mid_price"),
            "model_prob":        prop.get("model_prob"),
            "conservative_prob": prop.get("conservative_prob"),
            "hit_count":         prop.get("hit_count"),
            "games_played":      prop.get("games_played"),
            "edge":              prop.get("edge"),
        }
        results.append(record)
        logger.info(
            f"Prop settled: {player} {prop_type} — "
            f"Model {model_line} | Actual {actual_stat} | "
            f"{'✅ HIT' if hit else '❌ MISS'}"
        )

    return results
