"""
Phase 1 Outcome Settlement — checks ESPN for yesterday's final scores
and settles each pick as WON / LOST / PUSH, appending to state/history.json.

Called once per daily run (before today's analysis) to close out yesterday's picks.
Idempotent: already-settled picks are skipped via (date, game, bet_type, pick) dedup.
"""
import json
import logging
import re
import requests
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from src.config import HISTORY_FILE
from src.data.team_names import expand_city

logger = logging.getLogger(__name__)

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
PROP_HISTORY_PATH = Path("state/prop_history.json")
ESPN_SPORT_PATHS = {
    "NBA": "basketball/nba",
    "MLB": "baseball/mlb",
    "NHL": "hockey/nhl",    # added when NHL graduated to budget (June 2026)
    "NFL": "football/nfl",  # pre-added for NFL season (September+)
}

# Watchlist-only leagues (NHL, IPL, WNBA, MLS) — separate history file, no PnL tracking
WATCHLIST_HISTORY_PATH = Path("state/watchlist_history.json")
# How far back check_and_settle_watchlist() re-scans for picks that never
# settled. A single shot at yesterday meant one missed attempt (game not
# final at run time, transient ESPN error, name mismatch) stranded a pick
# PENDING forever. Re-scanning is idempotent -- settlement is keyed on
# (date, sport, pick, game) -- and costs one fetch per (sport, date) that
# still has something outstanding, so a quiet day costs nothing.
WATCHLIST_SETTLE_LOOKBACK_DAYS = 7

# Leagues ESPN dates by UTC, so an evening-Pacific kickoff lands on the next
# ESPN date. These need a second single-date lookup (NEVER a range — see
# _fetch_watchlist_final_scores).
_SOCCER_WATCHLIST = {"MLS", "WC", "LIGAMX"}

ESPN_WATCHLIST_PATHS = {
    "NHL": "hockey/nhl",
    "IPL": "cricket/ipl",
    "WNBA": "basketball/wnba",
    "MLS": "soccer/usa.1",
    "WC": "soccer/fifa.world",
    "LIGAMX": "soccer/mex.1",
    "CFB": "football/college-football",
}

# Rolling pending list for leagues whose games finish AFTER the morning run.
# Key = sport string, value = expected game duration in hours (used as settlement gate).
# Sports not listed here (NHL) settle date-based via check_and_settle_watchlist().
# Add future leagues here without touching any other constants:
#   "EPL": 2.5   — European soccer (~2h game + 30 min buffer)
#   "BBL": 4.5   — Big Bash League (same timing profile as IPL)
WATCHLIST_PENDING_PATH = Path("state/watchlist_pending.json")
WATCHLIST_PENDING_SPORTS: Dict[str, float] = {
    "IPL": 4.5,   # ~3.5 hr match + 1 hr buffer for rain delays / super overs
}

HISTORY_PATH = Path(HISTORY_FILE)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def check_and_settle(today: date) -> int:
    """
    Settle yesterday's picks against ESPN final scores.
    Appends new settled records to state/history.json.
    Returns the number of picks settled this run.
    """
    from datetime import timedelta
    yesterday = today - timedelta(days=1)

    # Avoid circular import — manager imports config, not outcome_checker
    from src.state.manager import load_state
    state = load_state(yesterday)
    if not state:
        logger.info(f"No state for {yesterday} — nothing to settle")
        return 0

    # Load already-settled records to avoid double counting
    existing = _load_history()
    settled_keys = {
        (r["date"], r["game"], r["bet_type"], r["pick"])
        for r in existing
    }

    # Fetch ESPN final scores for each sport we need
    sports_needed = set()
    for pick in state.get("singles", []):
        sports_needed.add(pick.get("sport", "").upper())
    for par in state.get("parlays", []):
        for leg in par.get("legs", []):
            sports_needed.add(leg.get("sport", "").upper())

    score_cache: Dict[str, Dict] = {}
    postponed_cache: Dict[str, set] = {}
    for sport in sports_needed & ESPN_SPORT_PATHS.keys():
        score_cache[sport] = _fetch_espn_final_scores(sport, yesterday)
        postponed_cache[sport] = _fetch_espn_postponed_games(sport, yesterday)

    # Build a (home_team, away_team, pick, bet_type) → market_prob lookup from
    # singles so we can compute reduced parlay profit when a leg is voided.
    _single_market_probs: Dict[tuple, float] = {}
    for _s in state.get("singles", []) + state.get("singles_display", []):
        _key = (
            _s.get("home_team", "").lower(),
            _s.get("away_team", "").lower(),
            _s.get("pick", "").lower(),
            _s.get("bet_type", "").lower(),
        )
        _prob = _s.get("market_prob_pct", 0)
        if _prob and _prob not in _single_market_probs:
            _single_market_probs[_key] = _prob / 100.0

    new_records: List[Dict] = []

    # ── Singles ──────────────────────────────────────────────────────────────
    for pick in state.get("singles", []):
        sport = pick.get("sport", "").upper()
        key = (yesterday.isoformat(), pick.get("game", ""), pick.get("bet_type", ""), pick.get("pick", ""))
        if key in settled_keys:
            continue

        score_data = _find_game_score(
            score_cache.get(sport, {}),
            pick.get("home_team", ""),
            pick.get("away_team", ""),
            commence_time=pick.get("commence_time", ""),
        )
        if not score_data:
            if _is_postponed(pick.get("home_team", ""), pick.get("away_team", ""),
                             postponed_cache.get(sport, set())):
                logger.info(f"Postponed (PUSH): {pick.get('game')} on {yesterday}")
                cost = pick.get("total_cost", 0) or 0
                new_records.append({
                    "date":             yesterday.isoformat(),
                    "type":             "single",
                    "sport":            sport,
                    "game":             pick.get("game", ""),
                    "bet_type":         pick.get("bet_type", ""),
                    "pick":             pick.get("pick", ""),
                    "home_team":        pick.get("home_team", ""),
                    "away_team":        pick.get("away_team", ""),
                    "edge_pct":         pick.get("edge_pct", 0),
                    "confidence":       pick.get("confidence", "MEDIUM"),
                    "model_prob_pct":   pick.get("model_prob_pct", 0),
                    "market_prob_pct":  pick.get("market_prob_pct", 0),
                    "cost":             cost,
                    "profit_if_win":    pick.get("profit_if_win", 0),
                    "result":           "PUSH",
                    "actual_pnl":       0.0,
                    "actual_home_score": None,
                    "actual_away_score": None,
                    "note":             "postponed",
                })
            else:
                logger.debug(f"Score not found for {pick.get('game')} on {yesterday}")
            continue

        result = _determine_outcome(
            pick.get("pick", ""),
            pick.get("bet_type", ""),
            pick.get("home_team", ""),
            pick.get("away_team", ""),
            score_data["home_score"],
            score_data["away_score"],
        )
        if result not in ("WON", "LOST", "PUSH", "LOST_TIE"):
            continue

        cost        = pick.get("total_cost", 0) or 0
        profit      = pick.get("profit_if_win", 0) or 0
        tie_settled = False
        if result == "LOST_TIE":
            # Booked as a LOSS (the pick did not win) but paid out at Kalshi's
            # $0.50-per-contract tie settlement, so the money is real.
            actual_pnl  = _tie_pnl(pick, cost)
            tie_settled = True
            result      = "LOST"
        else:
            actual_pnl = profit if result == "WON" else (0.0 if result == "PUSH" else -cost)

        new_records.append({
            "date":             yesterday.isoformat(),
            "type":             "single",
            "sport":            sport,
            "game":             pick.get("game", ""),
            "bet_type":         pick.get("bet_type", ""),
            "pick":             pick.get("pick", ""),
            "home_team":        pick.get("home_team", ""),
            "away_team":        pick.get("away_team", ""),
            "edge_pct":         pick.get("edge_pct", 0),
            "confidence":       pick.get("confidence", "MEDIUM"),
            "model_prob_pct":   pick.get("model_prob_pct", 0),
            "market_prob_pct":  pick.get("market_prob_pct", 0),
            "cost":             cost,
            "profit_if_win":    profit,
            "result":           result,
            "actual_pnl":       round(actual_pnl, 2),
            "tie_settled":      tie_settled,
            # Calibration: actual final scores for post-mortem analysis
            "actual_home_score": score_data["home_score"],
            "actual_away_score": score_data["away_score"],
        })

    # ── Parlays ───────────────────────────────────────────────────────────────
    for par in state.get("parlays", []):
        label = par.get("label", "")
        key = (yesterday.isoformat(), label, "Parlay", label)
        if key in settled_keys:
            continue

        legs = par.get("legs", [])
        if not legs:
            continue

        leg_results: List[str] = []
        for leg in legs:
            sport = leg.get("sport", "").upper()
            score_data = _find_game_score(
                score_cache.get(sport, {}),
                leg.get("home_team", ""),
                leg.get("away_team", ""),
                commence_time=leg.get("commence_time", ""),
            )
            if not score_data:
                if _is_postponed(leg.get("home_team", ""), leg.get("away_team", ""),
                                 postponed_cache.get(sport, set())):
                    leg_results.append("VOID")
                else:
                    leg_results.append("UNKNOWN")
                continue
            r = _determine_outcome(
                leg.get("pick", ""),
                leg.get("bet_type", ""),
                leg.get("home_team", ""),
                leg.get("away_team", ""),
                score_data["home_score"],
                score_data["away_score"],
            )
            # A tied NFL leg is a LOSING leg: the leg said "this team wins".
            # Kalshi's $0.50 settlement applies to a single contract, not to a
            # parlay leg, which needs its condition met to carry the parlay.
            leg_results.append("LOST" if r == "LOST_TIE" else r)

        if "UNKNOWN" in leg_results:
            continue  # genuinely pending — come back tomorrow

        # Settle parlay treating VOID legs as neutral (leg pushed out)
        active_results = [r for r in leg_results if r != "VOID"]
        if not active_results:
            result = "PUSH"  # every leg was postponed
        elif any(r == "LOST" for r in active_results):
            result = "LOST"
        elif all(r == "WON" for r in active_results):
            result = "WON"
        else:
            result = "PUSH"  # remaining active legs all pushed

        cost   = par.get("total_cost", 0) or 0
        profit = par.get("profit_if_win", 0) or 0

        # When a void leg reduces the parlay, recompute profit at surviving-leg odds.
        # Stake stays the same; combined market probability is the product of
        # surviving legs' market probs (looked up from today's singles list).
        void_count = leg_results.count("VOID")
        if result == "WON" and void_count > 0:
            combined_prob = 1.0
            ok = True
            for leg, lr in zip(legs, leg_results):
                if lr != "WON":
                    continue
                mk = (
                    leg.get("home_team", "").lower(),
                    leg.get("away_team", "").lower(),
                    leg.get("pick", "").lower(),
                    leg.get("bet_type", "").lower(),
                )
                p = _single_market_probs.get(mk, 0)
                if p <= 0 or p >= 1:
                    ok = False
                    break
                combined_prob *= p
            if ok and combined_prob > 0:
                profit = round(cost / combined_prob - cost, 2)
            # if we couldn't find odds, fall back to original profit_if_win

        actual_pnl = profit if result == "WON" else (0.0 if result == "PUSH" else -cost)

        new_records.append({
            "date":             yesterday.isoformat(),
            "type":             "parlay",
            "sport":            "PARLAY",
            "game":             label,
            "bet_type":         "Parlay",
            "pick":             label,
            "edge_pct":         par.get("edge_pct", 0),
            "confidence":       par.get("confidence", "MEDIUM"),
            "model_prob_pct":   par.get("combined_prob_pct", 0),
            "market_prob_pct":  0,
            "cost":             cost,
            "profit_if_win":    profit,
            "result":           result,
            "actual_pnl":       round(actual_pnl, 2),
            "tie_settled":      tie_settled,
            "legs":             [
                {"game": l.get("game"), "pick": l.get("pick"), "result": leg_results[i],
                 **({"note": "postponed"} if leg_results[i] == "VOID" else {})}
                for i, l in enumerate(legs)
            ],
            **({"note": "reduced_parlay"} if void_count > 0 else {}),
        })

    if new_records:
        _append_to_history(new_records)
        won   = sum(1 for r in new_records if r["result"] == "WON")
        lost  = sum(1 for r in new_records if r["result"] == "LOST")
        push  = sum(1 for r in new_records if r["result"] == "PUSH")
        pnl   = sum(r["actual_pnl"] for r in new_records)
        logger.info(
            f"Settled {len(new_records)} pick(s) from {yesterday}: "
            f"{won}W / {lost}L / {push}P | PnL: ${pnl:+.2f}"
        )
    else:
        logger.info(f"No new picks to settle from {yesterday}")

    return len(new_records)


# ---------------------------------------------------------------------------
# ESPN score fetching
# ---------------------------------------------------------------------------

def _fetch_espn_postponed_games(sport: str, game_date: date) -> set:
    """
    Returns a set of frozenset({home_name_lower, away_name_lower}) for games
    on game_date that ESPN marks as postponed (not completed, status=postponed).
    Used to distinguish 'postponed' from 'genuinely still in progress'.
    """
    path = ESPN_SPORT_PATHS.get(sport)
    if not path:
        return set()
    date_str = game_date.strftime("%Y%m%d")
    url = f"{ESPN_BASE}/{path}/scoreboard"
    try:
        r = requests.get(url, params={"dates": date_str}, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.error(f"ESPN postponed fetch failed ({sport}, {game_date}): {e}")
        return set()

    postponed = set()
    for event in data.get("events", []):
        comps = event.get("competitions", [])
        if not comps:
            continue
        comp = comps[0]
        status = comp.get("status", {}).get("type", {})
        if status.get("completed", False):
            continue
        # ESPN uses name="STATUS_POSTPONED" or description="Postponed"
        status_name = status.get("name", "").lower()
        status_desc = status.get("description", "").lower()
        if "postponed" not in status_name and "postponed" not in status_desc:
            continue
        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue
        home_comp = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_comp = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
        home_name = home_comp.get("team", {}).get("displayName", "").lower()
        away_name = away_comp.get("team", {}).get("displayName", "").lower()
        if home_name and away_name:
            postponed.add(frozenset({home_name, away_name}))
    logger.debug(f"ESPN {sport} {game_date}: {len(postponed)} postponed game(s)")
    return postponed


def _is_postponed(home_team: str, away_team: str, postponed_set: set) -> bool:
    """Check whether a game is in the postponed set (substring-tolerant)."""
    home_l = home_team.lower()
    away_l = away_team.lower()
    for pair in postponed_set:
        pair_list = list(pair)
        if len(pair_list) < 2:
            continue
        a, b = pair_list[0], pair_list[1]
        if ((a in home_l or home_l in a) and (b in away_l or away_l in b) or
                (b in home_l or home_l in b) and (a in away_l or away_l in a)):
            return True
    return False


def _fetch_espn_final_scores(sport: str, game_date: date) -> Dict:
    """
    Returns a dict keyed by frozenset({team_name_1, team_name_2}) → score data.
    Only includes completed games.
    """
    path = ESPN_SPORT_PATHS.get(sport)
    if not path:
        return {}

    date_str = game_date.strftime("%Y%m%d")
    url = f"{ESPN_BASE}/{path}/scoreboard"
    try:
        r = requests.get(url, params={"dates": date_str}, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.error(f"ESPN fetch failed ({sport}, {game_date}): {e}")
        return {}

    scores: Dict = {}
    for event in data.get("events", []):
        comps = event.get("competitions", [])
        if not comps:
            continue
        comp = comps[0]

        # Only settled games
        status = comp.get("status", {}).get("type", {})
        if not status.get("completed", False):
            continue

        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        # Build a lookup from homeAway → team name + score
        home_comp = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_comp = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_name  = home_comp.get("team", {}).get("displayName", "")
        away_name  = away_comp.get("team", {}).get("displayName", "")
        home_abbr  = home_comp.get("team", {}).get("abbreviation", "")
        away_abbr  = away_comp.get("team", {}).get("abbreviation", "")

        try:
            home_score = float(home_comp.get("score", 0))
            away_score = float(away_comp.get("score", 0))
        except (TypeError, ValueError):
            continue

        # First-5-innings scores (MLB F5 markets settle on these, NOT the final).
        # Summed from the per-inning linescores ESPN already returns. None when
        # the game hasn't reached 5 innings or the breakdown is unavailable —
        # callers must leave the pick PENDING rather than grade on the final.
        def _f5(c):
            ls = c.get("linescores") or []
            if len(ls) < 5:
                return None
            try:
                return float(sum(float(x.get("value", 0) or 0) for x in ls[:5]))
            except (TypeError, ValueError):
                return None

        entry = {
            "home_name":  home_name,
            "away_name":  away_name,
            "home_abbr":  home_abbr,
            "away_abbr":  away_abbr,
            "home_score": home_score,
            "away_score": away_score,
            "home_f5":    _f5(home_comp),
            "away_f5":    _f5(away_comp),
            "event_date": event.get("date", ""),
        }
        # Index by both name variants for flexible lookup.
        # DOUBLEHEADER-SAFE (Jul 8 2026): the same key can already hold the
        # day's OTHER game between these teams — chain it in "_alts" instead of
        # silently overwriting, so _find_game_score can pick by start time.
        # (Jul 7 bit us: both Cardinals picks graded against whichever game
        # ESPN listed last.)
        for k in {home_name.lower(), away_name.lower(),
                  home_abbr.lower() if home_abbr else "",
                  away_abbr.lower() if away_abbr else ""}:
            if not k:
                continue
            prev = scores.get(k)
            if prev is not None and prev is not entry:
                entry.setdefault("_alts", []).extend([p for p in [prev] + prev.get("_alts", [])
                                                      if p is not entry and p not in entry.get("_alts", [])])
            scores[k] = entry

    logger.debug(f"ESPN {sport} {game_date}: {len(scores)//4} completed game(s) found")
    return scores


_TEAM_NAME_SKIP_TOKENS = {
    "fc", "sc", "ac", "cf", "cd", "sk",
    "new", "los", "san", "fort", "real", "club", "the",
}

# FIFA country-name divergences between the Odds API and ESPN. ESPN uses
# "Czechia"-era names while the Odds API keeps traditional English names;
# substring and token-overlap matching both fail on these pairs (found on
# World Cup opening day: "Czechia" vs "Czech Republic" broke live cards and
# would have broken settlement). Applied after lowercasing + accent stripping
# by _norm_country().
_COUNTRY_ALIASES = {
    "czechia":                  "czech republic",
    "korea republic":           "south korea",
    "korea dpr":                "north korea",
    "ir iran":                  "iran",
    "cote d'ivoire":            "ivory coast",
    "cote divoire":             "ivory coast",
    "cabo verde":               "cape verde",
    "turkiye":                  "turkey",
    "usa":                      "united states",
    "united states of america": "united states",
}


def _norm_country(s: str) -> str:
    """Lowercase, strip accents, and map known FIFA naming divergences to a
    canonical form so 'Czechia' matches 'Czech Republic', 'Türkiye' matches
    'Turkey', etc."""
    import unicodedata
    low = unicodedata.normalize("NFKD", (s or "").lower())
    low = "".join(c for c in low if not unicodedata.combining(c)).strip()
    return _COUNTRY_ALIASES.get(low, low)


def _fold_team(s: str) -> str:
    """Name key for grading: lowercase, no accents, no periods or apostrophes,
    single spaces. Dec 30 2026: "St Louis Blues" (our pick) never matched
    ESPN's "St. Louis Blues", nor "San Jose State" "San José State", so those
    picks sat UNKNOWN in the shadow log from Oct 6 (money history settles by
    another path and was unaffected)."""
    low = _norm_country(s)
    low = re.sub(r"[.'\u2019]", "", low)
    return re.sub(r"\s+", " ", low).strip()


def _team_name_tokens(s: str) -> list:
    """Tokenise a team name for fallback matching — drops league suffixes and
    generic city prefixes that don't disambiguate teams."""
    if not s:
        return []
    return [
        t for t in s.lower().replace(".", " ").split()
        if len(t) >= 3 and t not in _TEAM_NAME_SKIP_TOKENS
    ]


def _team_token_overlap_match(query: str, key: str) -> bool:
    """
    Token-overlap fallback for team-name matching. Handles names that defeat
    substring matching due to reordering or singular/plural variants.

    Example: ESPN's "Red Bull New York" vs Odds API's "New York Red Bulls" —
    last token "bulls" (plural) doesn't appear in "red bull new york"
    (singular). Token overlap catches it via bull↔bulls prefix match.

    Requires ≥ 2 substantial token overlaps to avoid false positives like
    NYCFC ↔ NY Red Bulls (only "york" overlaps).
    """
    # Country-alias normalisation first: catches FIFA naming divergences
    # ("Czechia" ↔ "Czech Republic") that defeat both substring and token
    # matching — including single-token names the gate below would reject.
    nq, nk = _norm_country(query), _norm_country(key)
    if nq and nq == nk:
        return True
    query, key = nq, nk

    q_tok = _team_name_tokens(query)
    k_tok = _team_name_tokens(key)
    if len(q_tok) < 2 or len(k_tok) < 2:
        return False
    used = set()
    matched = 0
    for a in q_tok:
        for j, b in enumerate(k_tok):
            if j in used:
                continue
            # Exact OR one-is-prefix-of-other (handles bull/bulls, dynamo/dynamos)
            if a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a))):
                used.add(j)
                matched += 1
                break
    return matched >= 2


def _pick_closest_variant(entry: Dict, commence_time: str) -> Dict:
    """Doubleheader disambiguation: when an entry carries "_alts" (the same
    teams played more than once that day), return the variant whose ESPN start
    time is closest to the pick's commence_time. Without a commence_time (or
    parseable dates) the primary entry is returned unchanged."""
    alts = entry.get("_alts")
    if not alts or not commence_time:
        return entry
    def gap(e):
        try:
            a = datetime.fromisoformat((e.get("event_date") or "").replace("Z", "+00:00"))
            b = datetime.fromisoformat(commence_time.replace("Z", "+00:00"))
            return abs((a - b).total_seconds())
        except Exception:
            return float("inf")
    return min([entry] + alts, key=gap)


def _find_game_score(
    scores: Dict,
    home_team: str,
    away_team: str,
    commence_time: str = "",
) -> Optional[Dict]:
    """
    Match a pick's home/away team pair against ESPN score data.
    Returns the score entry or None if not found / not yet final.
    When commence_time is provided and the teams played a doubleheader,
    the game closest in start time is returned.
    """
    if not scores:
        return None

    # Try direct lookup by home team name (case-insensitive, partial)
    for query in [home_team.lower(), away_team.lower()]:
        entry = scores.get(query)
        if entry:
            return _pick_closest_variant(entry, commence_time)
        # Partial match: check if query is a substring of any key
        for key, val in scores.items():
            if query and (query in key or key in query):
                return _pick_closest_variant(val, commence_time)

    # Token-overlap fallback — handles reordered / singular-vs-plural names
    # (e.g. ESPN "Red Bull New York" ↔ Odds API "New York Red Bulls").
    for query in [home_team, away_team]:
        if not query:
            continue
        for key, val in scores.items():
            if _team_token_overlap_match(query, key):
                return _pick_closest_variant(val, commence_time)

    return None


# ---------------------------------------------------------------------------
# Outcome determination
# ---------------------------------------------------------------------------

def _tie_pnl(pick: Dict, cost: float) -> float:
    """P&L when an NFL moneyline game ends tied.

    Kalshi resolves the contract at $0.50 rather than $0 or a refund, so the
    result depends on what we paid: buying under 50c profits on a tie, buying
    over 50c loses. Falls back to treating it as a refund only when the
    contract count is unknown, which is strictly safer than assuming a payout.
    """
    n = pick.get("num_contracts") or 0
    if not n:
        price = pick.get("contract_price") or 0
        n = round(cost / price) if price else 0
    if not n:
        return 0.0
    return round(0.50 * n - cost, 2)


def _determine_outcome(
    pick: str,
    bet_type: str,
    home_team: str,
    away_team: str,
    home_score: float,
    away_score: float,
) -> str:
    """
    Returns 'WON', 'LOST', or 'PUSH'.
    Handles Moneyline, Total (Over/Under), and Spread bets.
    """
    # Team matching below is bidirectional substring, and "ny jets" is NOT a
    # substring of "new york jets" (nor the reverse), so a pick carrying the
    # feed's city shorthand matched neither side and returned UNKNOWN — leaving
    # every New York pick permanently unsettled. Expand both ends first.
    pick      = expand_city(pick)
    home_team = expand_city(home_team)
    away_team = expand_city(away_team)

    bt = bet_type.lower().strip()

    # ── Moneyline ────────────────────────────────────────────────────────────
    if bt in ("moneyline", "h2h"):
        home_won = home_score > away_score
        # pick should be the team name (or contain it)
        pick_lower = _fold_team(pick)
        home_lower = _fold_team(home_team)
        away_lower = _fold_team(away_team)

        if home_score == away_score:
            # ⚠️ A TIED MONEYLINE IS NOT A PUSH ON KALSHI.
            # Every KXNFLGAME market carries: "If the game ends in a tie, the
            # market will resolve to $0.50 for each team" (verified across all
            # 56 live markets Oct 2026). There is no separate Tie market in NFL,
            # unlike soccer — where a "Tie" market DOES exist, so a draw
            # correctly loses a team contract via _determine_mls_outcome.
            #
            # So a tie is neither a refund nor a total loss: the contract pays
            # $0.50. Returning a distinct marker lets the caller book the real
            # money while still recording the bet as a LOSS, which is the user's
            # call (Oct 2026) and the right one for judging the MODEL — the pick
            # was "this team wins", and the team did not win.
            return "LOST_TIE"

        # Check if pick refers to home team
        if home_lower and (home_lower in pick_lower or pick_lower in home_lower):
            return "WON" if home_won else "LOST"
        # Check if pick refers to away team
        if away_lower and (away_lower in pick_lower or pick_lower in away_lower):
            return "WON" if not home_won else "LOST"

        logger.warning(f"Moneyline: could not match pick '{pick}' to '{home_team}' or '{away_team}'")
        return "UNKNOWN"

    # ── Total (Over / Under) ─────────────────────────────────────────────────
    if bt == "total":
        match = re.search(r"(over|under)\s+([\d.]+)", pick, re.IGNORECASE)
        if not match:
            logger.warning(f"Total: cannot parse line from pick '{pick}'")
            return "UNKNOWN"
        direction = match.group(1).lower()
        line      = float(match.group(2))
        actual    = home_score + away_score

        if actual == line:
            return "PUSH"
        over_hit = actual > line
        return "WON" if (direction == "over") == over_hit else "LOST"

    # ── Spread ───────────────────────────────────────────────────────────────
    if bt in ("spread", "point_spread"):
        # pick format: "Boston Celtics +3.5" or "Los Angeles Lakers -7.0"
        match = re.search(r"([+-][\d.]+)\s*$", pick)
        if not match:
            logger.warning(f"Spread: cannot parse spread from pick '{pick}'")
            return "UNKNOWN"
        spread = float(match.group(1))
        # Integer lines (e.g. +2.0) can produce pushes; nudge ±0.5 toward zero
        # to match edge_finder behaviour (picks stored before the .5 fix).
        if spread != 0 and spread % 1 == 0:
            spread = spread - 0.5 if spread > 0 else spread + 0.5

        # Determine which team the spread applies to.
        # De-accent pick_team so accented names like "Curaçao" match the normed
        # home/away strings (e.g. "curacao") that _determine_mls_outcome passes in.
        pick_team = _fold_team(re.sub(r"[+-][\d.]+\s*$", "", pick).strip())
        home_lower = _fold_team(home_team)
        away_lower = _fold_team(away_team)

        if home_lower and (home_lower in pick_team or pick_team in home_lower):
            adjusted = home_score + spread - away_score
        elif away_lower and (away_lower in pick_team or pick_team in away_lower):
            adjusted = away_score + spread - home_score
        else:
            logger.warning(f"Spread: could not match pick team '{pick_team}' to '{home_team}' or '{away_team}'")
            return "UNKNOWN"

        if adjusted == 0:
            return "PUSH"
        return "WON" if adjusted > 0 else "LOST"

    logger.warning(f"Unrecognised bet type '{bet_type}' — cannot settle")
    return "UNKNOWN"


def _determine_f5_outcome(pick: str, bet_type: str, home_team: str, away_team: str,
                          home_f5: float, away_f5: float) -> str:
    """
    Grade a first-5-innings bet on the score AFTER 5 INNINGS (not the final).

    F5 is a 3-way market — a 5-inning game can be level — so:
      • "F5 Moneyline": a tie is a LOSS for a team pick (like soccer ML)
      • "F5 Tie":       WON iff level after 5
      • "F5 Spread":    ±1.5 run line applied to the 5-inning margin
      • "F5 Total":     over/under the 5-inning combined runs
    Returns WON / LOST / PUSH / UNKNOWN.
    """
    bt = (bet_type or "").lower().strip()
    if home_f5 is None or away_f5 is None:
        return "UNKNOWN"
    hl, al = (home_team or "").lower(), (away_team or "").lower()
    pl = (pick or "").lower()

    if bt == "f5 tie":
        return "WON" if home_f5 == away_f5 else "LOST"

    if bt == "f5 moneyline":
        if home_f5 == away_f5:
            return "LOST"          # tie loses a team pick
        home_won = home_f5 > away_f5
        if hl and (hl in pl or pl in hl):
            return "WON" if home_won else "LOST"
        if al and (al in pl or pl in al):
            return "WON" if not home_won else "LOST"
        return "UNKNOWN"

    if bt == "f5 spread":
        m = re.search(r"([+-]\d+(?:\.\d+)?)\s*$", pick or "")
        if not m:
            return "UNKNOWN"
        line = float(m.group(1))
        team = re.sub(r"[+-][\d.]+\s*$", "", pick or "").strip().lower()
        if hl and (hl in team or team in hl):
            margin = home_f5 - away_f5
        elif al and (al in team or team in al):
            margin = away_f5 - home_f5
        else:
            return "UNKNOWN"
        adj = margin + line
        return "WON" if adj > 0 else ("PUSH" if adj == 0 else "LOST")

    if bt == "f5 total":
        m = re.search(r"([\d.]+)\s*$", pick or "")
        if not m:
            return "UNKNOWN"
        line = float(m.group(1))
        total = home_f5 + away_f5
        if total == line:
            return "PUSH"
        if pl.startswith("over"):
            return "WON" if total > line else "LOST"
        if pl.startswith("under"):
            return "WON" if total < line else "LOST"
        return "UNKNOWN"

    return "UNKNOWN"


def _determine_mls_outcome(pick: str, bet_type: str, home_team: str, away_team: str,
                            home_score: float, away_score: float) -> str:
    """
    MLS-specific outcome determination.
    Key difference from _determine_outcome():
      - Moneyline: draw (home_score == away_score) -> LOST (not PUSH)
      - Draw bet_type: WON if draw, LOST otherwise
      - Total, Spread: delegate to _determine_outcome()
    """
    bt = bet_type.lower().strip()
    # Country-alias normalisation so ESPN's "Czechia" settles picks stored as
    # "Czech Republic" (and similar FIFA divergences). No-op for club teams —
    # _norm_country only lowercases/de-accents names without an alias entry.
    home_team = _norm_country(home_team)
    away_team = _norm_country(away_team)
    if bt == "draw":
        return "WON" if home_score == away_score else "LOST"
    if bt in ("moneyline", "h2h"):
        if home_score == away_score:
            return "LOST"  # soccer: draw = loss for ML picks
        pick_lower = _norm_country(pick)
        home_lower = home_team.lower()
        away_lower = away_team.lower()
        home_won = home_score > away_score
        if home_lower and (home_lower in pick_lower or pick_lower in home_lower):
            return "WON" if home_won else "LOST"
        if away_lower and (away_lower in pick_lower or pick_lower in away_lower):
            return "WON" if not home_won else "LOST"
        return "UNKNOWN"
    # Total and Spread use existing logic
    return _determine_outcome(pick, bet_type, home_team, away_team, home_score, away_score)


# ---------------------------------------------------------------------------
# History file I/O
# ---------------------------------------------------------------------------

def _load_history() -> List[Dict]:
    if not HISTORY_PATH.exists():
        return []
    try:
        with open(HISTORY_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"Failed to load history: {e}")
        return []


def _append_to_history(records: List[Dict]) -> None:
    existing = _load_history()
    existing.extend(records)
    HISTORY_PATH.parent.mkdir(exist_ok=True)
    try:
        with open(HISTORY_PATH, "w") as f:
            json.dump(existing, f, indent=2, default=str)
        logger.info(f"History updated → {HISTORY_PATH} ({len(existing)} total records)")
    except Exception as e:
        logger.error(f"Failed to write history: {e}")


# ---------------------------------------------------------------------------
# Quick summary helper (used by report generator later)
# ---------------------------------------------------------------------------

def load_performance_summary() -> Dict:
    """
    Returns a summary dict for the report:
      total_bets, won, lost, push, win_rate_pct, total_pnl,
      roi_pct (PnL / total_cost * 100), by_confidence, recent_30
    """
    records = _load_history()
    if not records:
        return {}

    def _stats(subset: List[Dict]) -> Dict:
        won   = sum(1 for r in subset if r.get("result") == "WON")
        lost  = sum(1 for r in subset if r.get("result") == "LOST")
        push  = sum(1 for r in subset if r.get("result") == "PUSH")
        total = won + lost + push
        pnl   = sum(r.get("actual_pnl", 0) for r in subset)
        cost  = sum(r.get("cost", 0) for r in subset)
        return {
            "total": total,
            "won":   won,
            "lost":  lost,
            "push":  push,
            "win_rate_pct": round(won / (won + lost) * 100, 1) if (won + lost) > 0 else None,
            "total_pnl":    round(pnl, 2),
            "roi_pct":      round(pnl / cost * 100, 1) if cost > 0 else None,
        }

    settled = [r for r in records if r.get("result") in ("WON", "LOST", "PUSH")]
    summary = _stats(settled)

    # Break down by confidence tier
    by_conf: Dict[str, Dict] = {}
    for conf in ("HIGH", "MEDIUM"):
        subset = [r for r in settled if r.get("confidence") == conf]
        if subset:
            by_conf[conf] = _stats(subset)
    summary["by_confidence"] = by_conf

    # Break down by sport, DERIVED FROM THE REGISTRY rather than a hardcoded
    # list. A hardcoded list is how a graduated sport silently loses its
    # performance tile — the same class of bug that left the CFB tab
    # unreachable (Sep 2026). Any sport with track_in_main_history=True gets a
    # tile automatically the moment it has a settled record.
    by_sport: Dict[str, Dict] = {}
    try:
        from src.sports.registry import REGISTRY
        tracked = [e.label.upper() for e in REGISTRY.values()
                   if e.caps.track_in_main_history]
    except Exception:
        tracked = ["MLB", "NHL", "NFL", "NBA"]
    # Anything already present in history counts too, so a retired sport keeps
    # its record rather than vanishing from the panel.
    seen = {r.get("sport") for r in settled if r.get("sport")}
    for sport in ["PARLAY"] + sorted(set(tracked) | seen - {"PARLAY"}):
        subset = [r for r in settled if r.get("sport") == sport]
        if subset:
            by_sport[sport] = _stats(subset)
    summary["by_sport"] = by_sport

    # Last 30 bets (chronological)
    summary["recent_30"] = settled[-30:]

    # Full settled list (used by JS for live chart updates)
    summary["all_records"] = settled

    return summary


# ---------------------------------------------------------------------------
# Phase 2 — Chart data (pre-computed SVG coordinates)
# ---------------------------------------------------------------------------

# SVG canvas constants (viewBox="0 0 460 130")
_SVG_W, _SVG_H   = 460, 130
_PAD_L, _PAD_R   = 42, 12
_PAD_T, _PAD_B   = 10, 28
_PLOT_W = _SVG_W - _PAD_L - _PAD_R   # 406
_PLOT_H = _SVG_H - _PAD_T - _PAD_B   # 92


def _sx(i: int, n: int) -> float:
    """Map index i (0-based) to SVG x coordinate."""
    if n <= 1:
        return _PAD_L + _PLOT_W / 2
    return _PAD_L + i / (n - 1) * _PLOT_W


def _sy(val: float, lo: float, hi: float) -> float:
    """Map value to SVG y coordinate (inverted — SVG y increases downward)."""
    if hi == lo:
        return _PAD_T + _PLOT_H / 2
    frac = (val - lo) / (hi - lo)
    return _PAD_T + _PLOT_H * (1 - frac)


def _points_str(coords: list) -> str:
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)


def build_chart_data() -> Dict:
    """
    Returns pre-computed chart data for Phase 2 visualizations:
      - Cumulative PnL SVG polyline
      - Rolling win-rate SVG polyline
      - Calibration table rows
    All SVG coordinates are computed here so the Jinja template stays simple.
    """
    records = _load_history()
    settled = [r for r in records if r.get("result") in ("WON", "LOST", "PUSH")]

    if len(settled) < 3:
        return {"has_data": False}

    # ── Cumulative PnL series ────────────────────────────────────────────────
    cum = 0.0
    pnl_series: List[Dict] = []
    for i, r in enumerate(settled):
        cum += r.get("actual_pnl", 0.0)
        pnl_series.append({"i": i, "date": r.get("date", ""), "cum": round(cum, 2)})

    pnl_vals   = [p["cum"] for p in pnl_series]
    pnl_lo     = min(pnl_vals + [0])   # always include 0 in range
    pnl_hi     = max(pnl_vals + [0])
    if pnl_hi == pnl_lo:
        pnl_hi = pnl_lo + 1

    n = len(pnl_series)
    pnl_coords = [(_sx(p["i"], n), _sy(p["cum"], pnl_lo, pnl_hi)) for p in pnl_series]

    # Zero line y-position
    zero_y = round(_sy(0, pnl_lo, pnl_hi), 1)

    # Y-axis labels (top, zero if interior, bottom) — deduplicate when zero == min or max
    pnl_y_labels = [
        {"y": round(_sy(pnl_hi, pnl_lo, pnl_hi), 1), "val": f"${pnl_hi:+.0f}"},
        {"y": round(_sy(pnl_lo, pnl_lo, pnl_hi), 1), "val": f"${pnl_lo:+.0f}"},
    ]
    # Only add zero label if it's meaningfully between min and max (not at either edge)
    if pnl_lo < 0 < pnl_hi:
        pnl_y_labels.insert(1, {"y": round(zero_y, 1), "val": "$0"})

    # Colour segments: green above zero, red below
    # Split polyline into above-zero and below-zero segments
    pnl_above = _points_str([(x, y) for (x, y), p in zip(pnl_coords, pnl_series) if p["cum"] >= 0])
    pnl_below = _points_str([(x, y) for (x, y), p in zip(pnl_coords, pnl_series) if p["cum"] < 0])
    pnl_all   = _points_str(pnl_coords)

    # ── Rolling win-rate series (window = 20, show from bet 3 onwards) ───────
    WINDOW     = 20
    MIN_SHOW   = 3
    wr_series: List[Dict] = []
    for i in range(MIN_SHOW - 1, len(settled)):
        window    = settled[max(0, i - WINDOW + 1): i + 1]
        decisions = [r for r in window if r.get("result") in ("WON", "LOST")]
        if not decisions:
            continue
        rate = sum(1 for r in decisions if r["result"] == "WON") / len(decisions) * 100
        wr_series.append({"i": i, "rate": round(rate, 1)})

    wr_points = ""
    ref50_y   = round(_sy(50, 0, 100), 1)
    if wr_series:
        nw = len(settled)
        wr_coords  = [(_sx(p["i"], nw), _sy(p["rate"], 0, 100)) for p in wr_series]
        wr_points  = _points_str(wr_coords)

    wr_y_labels = [
        {"y": round(_sy(100, 0, 100), 1), "val": "100%"},
        {"y": round(_sy(50,  0, 100), 1), "val":  "50%"},
        {"y": round(_sy(0,   0, 100), 1), "val":   "0%"},
    ]

    # ── Calibration table ────────────────────────────────────────────────────
    BUCKETS = [
        ("3–8%",   0.03, 0.08),
        ("8–15%",  0.08, 0.15),
        ("15–20%", 0.15, 0.20),
        ("20–25%", 0.20, 0.25),
        ("25%+",   0.25, 1.00),
    ]
    calibration = []
    for label, lo, hi in BUCKETS:
        bets      = [r for r in settled if lo <= r.get("edge_pct", 0) / 100 < hi
                     or (hi == 1.0 and r.get("edge_pct", 0) / 100 >= lo)]
        decisions = [r for r in bets if r.get("result") in ("WON", "LOST")]
        won       = sum(1 for r in decisions if r["result"] == "WON")
        actual    = round(won / len(decisions) * 100, 1) if decisions else None
        avg_model = round(
            sum(r.get("model_prob_pct", 50) for r in bets) / len(bets), 1
        ) if bets else None
        # Delta: positive means model was pessimistic (we beat expectations)
        delta     = round(actual - avg_model, 1) if (actual is not None and avg_model is not None) else None
        calibration.append({
            "bucket":          label,
            "count":           len(bets),
            "decisions":       len(decisions),
            "actual_win_pct":  actual,
            "avg_model_pct":   avg_model,
            "delta":           delta,
        })

    # X-axis: first and last date labels
    x_labels = []
    if pnl_series:
        x_labels = [
            {"x": round(_sx(0,  n), 1), "val": pnl_series[0]["date"][5:]},   # MM-DD
            {"x": round(_sx(n-1, n), 1), "val": pnl_series[-1]["date"][5:]},
        ]
        if n > 2:
            mid = n // 2
            x_labels.insert(1, {"x": round(_sx(mid, n), 1), "val": pnl_series[mid]["date"][5:]})

    return {
        "has_data":       True,
        "total_bets":     len(settled),
        "svg_w":          _SVG_W,
        "svg_h":          _SVG_H,
        "pad_l":          _PAD_L,
        "pad_t":          _PAD_T,
        "plot_h":         _PLOT_H,
        # PnL chart
        "pnl_all":        pnl_all,
        "pnl_above":      pnl_above,
        "pnl_below":      pnl_below,
        "zero_y":         zero_y,
        "pnl_y_labels":   pnl_y_labels,
        "x_labels":       x_labels,
        "final_pnl":      round(cum, 2),
        # Win-rate chart
        "wr_points":      wr_points,
        "ref50_y":        ref50_y,
        "wr_y_labels":    wr_y_labels,
        "has_wr":         bool(wr_series),
        # Calibration
        "calibration":    calibration,
        # Raw settled records for client-side heatmap
        "all_records":    settled,
    }


# ---------------------------------------------------------------------------
# Prop model accuracy — settlement + summary
# ---------------------------------------------------------------------------

def check_and_settle_props(today: date) -> int:
    """
    Settle prop projections against ESPN box score actuals.

    Primary window (runs every day):
      - yesterday's props  — always attempted
      - today's props      — settled if games are already final in ESPN
                             (handles same-day settlement for manual evening runs)

    Catch-up window (days 2 and 3 back) — only runs when those records are
    genuinely absent from prop_history.  Emits a WARNING log when it fires
    so unexpected catches are visible in the workflow log.  A catch-up hit
    means a prior morning run failed to settle that day; the warning is the
    signal to investigate.

    Appends new settled records to state/prop_history.json.
    Returns the total number of props newly settled this run.
    """
    from src.state.manager import load_state
    from src.data.prop_outcomes import check_prop_outcomes

    existing      = _load_prop_history()
    existing = [
        {**r, "prop_type": "Hits Over"} if r.get("prop_type") == "Hits Over (1+)" else r
        for r in existing
    ]
    existing_keys = {(r["date"], r["player"], r["prop_type"]) for r in existing}
    all_new: List[Dict] = []

    # Primary window: yesterday + today
    primary_dates  = [today - timedelta(days=1), today]
    # Catch-up window: 2 and 3 days ago (ESPN box scores still available)
    catchup_dates  = [today - timedelta(days=3), today - timedelta(days=2)]

    for settle_date in primary_dates + catchup_dates:
        is_catchup = settle_date in catchup_dates
        state = load_state(settle_date)
        if not state:
            continue
        props = state.get("props", [])
        if not props:
            continue

        # For catch-up dates: skip entirely if every prop for that date is already
        # settled — avoids ESPN calls on days that settled correctly.
        if is_catchup:
            props_in_history = sum(
                1 for p in props
                if (settle_date.isoformat(), p.get("player", ""), p.get("prop_type", "")) in existing_keys
            )
            if props_in_history == len(props):
                continue  # all settled — no catch-up needed

        settled = check_prop_outcomes(props, settle_date)
        if not settled:
            continue

        new = [
            r for r in settled
            if (r["date"], r["player"], r["prop_type"]) not in existing_keys
        ]
        if new and is_catchup:
            logger.warning(
                f"Prop catch-up settlement: {len(new)} prop(s) for {settle_date} "
                f"were not in prop_history — prior morning run may have failed. "
                f"Players: {[r['player'] for r in new]}"
            )
        all_new.extend(new)
        # Keep existing_keys current so later dates don't double-count earlier ones
        for r in new:
            existing_keys.add((r["date"], r["player"], r["prop_type"]))

    if all_new:
        _append_to_prop_history(existing + all_new)
        dnps   = sum(1 for r in all_new if r.get("dnp"))
        hits   = sum(1 for r in all_new if r.get("hit") is True)
        misses = len(all_new) - hits - dnps
        dnp_str = f" / {dnps} DNP" if dnps else ""
        logger.info(
            f"Prop settlement: {len(all_new)} prop(s) settled — "
            f"{hits} hit / {misses} miss{dnp_str}"
        )

    return len(all_new)


def load_prop_accuracy(start: Optional[str] = None, end: Optional[str] = None,
                       skeleton: Optional[Dict[str, List[str]]] = None) -> Dict:
    """
    Returns a summary of prop model accuracy for the report:
      total, hit_rate, by_type, by_conf, recent (last 20)

    `start`/`end` (Dec 10 2026, the Analytics before/since switch) keep only
    records with start <= date < end. Both are FULL "YYYY-MM-DD" strings, so
    the comparison stays correct across a year change. `skeleton`
    ({sport: [prop_type, ...]}, normally the unfiltered view's) makes every
    league/type row exist in every period, at zero when it has no records —
    the user's spec: a stat we did not have in a period reads as zero.

    Also returns hist_* variants that exclude today's already-settled props.
    These are used as the JS baseline in data-hist-* attributes so that
    updatePropAccuracy() can add today's ESPN-confirmed results without
    double-counting props already written to history by the morning workflow.
    """
    records = _load_prop_history()
    # Normalise legacy "Hits Over (1+)" → "Hits Over" so they share one table row
    records = [
        {**r, "prop_type": "Hits Over"} if r.get("prop_type") == "Hits Over (1+)" else r
        for r in records
    ]
    # Exclude DNP records from accuracy stats — player didn't play, model not at fault
    records = [r for r in records if not r.get("dnp")]
    if start:
        records = [r for r in records if str(r.get("date", "")) >= start]
    if end:
        records = [r for r in records if str(r.get("date", "")) < end]
    if not records and not (start or end):
        return {}
    skeleton = skeleton or {}

    from datetime import datetime, timezone, timedelta as _td
    def _pacific_today() -> str:
        now_utc = datetime.now(timezone.utc)
        offset = -7 if 3 <= now_utc.month <= 10 else -8
        return (now_utc + _td(hours=offset)).date().isoformat()
    today_str     = _pacific_today()
    hist_records  = [r for r in records if r.get("date", "") < today_str]
    today_records = [r for r in records if r.get("date", "") == today_str]

    def _acc(subset: List[Dict]) -> Dict:
        total  = len(subset)
        hits   = sum(1 for r in subset if r.get("hit"))
        projs  = [r.get("model_line", 0) for r in subset]
        actuals = [r.get("actual_stat", 0) for r in subset]
        avg_proj   = round(sum(projs)   / total, 1) if total else None
        avg_actual = round(sum(actuals) / total, 1) if total else None
        avg_err    = round((sum(actuals) - sum(projs)) / total, 1) if total else None
        return {
            "total":      total,
            "hits":       hits,
            "misses":     total - hits,
            "hit_rate":   round(hits / total * 100, 1) if total else None,
            "avg_proj":   avg_proj,
            "avg_actual": avg_actual,
            "avg_err":    avg_err,   # positive = we under-projected (players outperformed)
        }

    # Discover all prop types present in history — no hardcoded list,
    # so any new prop type (Hits, HRs, Steals, Blocks, etc.) appears
    # automatically once it has at least one settled record.
    seen_types: list = []
    for r in records:
        pt = r.get("prop_type", "")
        if pt and pt not in seen_types:
            seen_types.append(pt)
    for _types in skeleton.values():
        for pt in _types:
            if pt not in seen_types:
                seen_types.append(pt)
    _keep_empty = bool(skeleton)

    by_type: Dict[str, Dict] = {}
    hist_by_type: Dict[str, Dict] = {}
    for pt in seen_types:
        subset      = [r for r in records      if r.get("prop_type") == pt]
        hist_subset = [r for r in hist_records if r.get("prop_type") == pt]
        if subset or _keep_empty:
            by_type[pt]      = _acc(subset)
            hist_by_type[pt] = _acc(hist_subset)

    by_conf: Dict[str, Dict] = {}
    hist_by_conf: Dict[str, Dict] = {}
    for conf in ("HIGH", "MEDIUM"):
        subset      = [r for r in records      if r.get("confidence") == conf]
        hist_subset = [r for r in hist_records if r.get("confidence") == conf]
        if subset or _keep_empty:
            by_conf[conf]      = _acc(subset)
            hist_by_conf[conf] = _acc(hist_subset)

    # Break down by sport across ALL settled records (not just recent-20)
    seen_sports: list = []
    for r in records:
        sp = r.get("sport", "")
        if sp and sp not in seen_sports:
            seen_sports.append(sp)
    for sp in skeleton:
        if sp not in seen_sports:
            seen_sports.append(sp)

    by_sport: Dict[str, Dict] = {}
    hist_by_sport: Dict[str, Dict] = {}
    for sp in seen_sports:
        subset      = [r for r in records      if r.get("sport") == sp]
        hist_subset = [r for r in hist_records if r.get("sport") == sp]
        if subset or _keep_empty:
            by_sport[sp]      = _acc(subset)
            hist_by_sport[sp] = _acc(hist_subset)

    # Prop types grouped UNDER each sport, for a sport-grouped accuracy table
    # (so NBA points/rebounds/assists sit together, MLB strikeouts/hits together,
    # instead of all prop types mixed). Per-type stats are identical to by_type
    # (a prop type belongs to one sport), just nested by sport.
    by_sport_type: Dict[str, Dict] = {}
    for sp in seen_sports:
        sp_records = [r for r in records if r.get("sport") == sp]
        sp_types: list = []
        for r in sp_records:
            pt = r.get("prop_type", "")
            if pt and pt not in sp_types:
                sp_types.append(pt)
        for pt in skeleton.get(sp, []):
            if pt not in sp_types:
                sp_types.append(pt)
        nested: Dict[str, Dict] = {}
        for pt in sp_types:
            sub = [r for r in sp_records if r.get("prop_type") == pt]
            if sub or _keep_empty:
                nested[pt] = _acc(sub)
        if nested:
            by_sport_type[sp] = nested

    # ⚠️ Baseline per (sport, type). "Points Over" and "Assists Over" exist in
    # BOTH NBA and NHL, so a baseline keyed by type alone gave the NHL row the
    # NBA history, and the live updater then added NHL results into it.
    hist_by_sport_type: Dict[str, Dict] = {}
    for sp in seen_sports:
        nested_h: Dict[str, Dict] = {}
        for pt in by_sport_type.get(sp, {}):
            nested_h[pt] = _acc([r for r in hist_records
                                 if r.get("sport") == sp and r.get("prop_type") == pt])
        hist_by_sport_type[sp] = nested_h

    hist_all = _acc(hist_records)

    return {
        "total":         len(records),
        "all":           _acc(records),
        "by_type":       by_type,
        "by_sport_type": by_sport_type,
        "by_conf":       by_conf,
        "by_sport":      by_sport,
        "recent":        records[-20:],   # last 20 for display in report
        # Before-today baselines for JS data-hist-* attributes (avoids double-count)
        "hist_total":    len(hist_records),
        "hist_all":      hist_all,
        "hist_by_type":  hist_by_type,
        "hist_by_conf":  hist_by_conf,
        "hist_by_sport": hist_by_sport,
        "hist_by_sport_type": hist_by_sport_type,
        "today_total":   len(today_records),
    }


def build_prop_chart_data(start: Optional[str] = None, end: Optional[str] = None) -> Dict:
    """
    Pre-computes SVG coordinates for the prop hit-rate trend chart.
    Uses the same SVG canvas constants as build_chart_data().

    Returns:
      has_data         — False if fewer than 3 historical props
      wr_points        — SVG polyline points for rolling hit rate
      ref50_y          — y-coordinate of the 50% reference line
      wr_y_labels      — list of {y, val} for y-axis ticks
      x_labels         — list of {x, val} for x-axis date labels
      total            — number of hist records used
      hist_records_json — JSON string of {date, hit} for each hist record
                          (embedded in the page so JS can extend the chart live)
    """
    records = _load_prop_history()
    # Same period filter as load_prop_accuracy (full ISO dates, year-safe).
    if start:
        records = [r for r in records if str(r.get("date", "")) >= start]
    if end:
        records = [r for r in records if str(r.get("date", "")) < end]

    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    def _pac_today() -> str:
        now_utc = _dt.now(_tz.utc)
        offset = -7 if 3 <= now_utc.month <= 10 else -8
        return (now_utc + _td(hours=offset)).date().isoformat()

    today_str    = _pac_today()
    # ⚠️ DNP rows (hit=None, dnp=True) are NOT misses — a scratched player's
    # prop has no result. Before Dec 2 2026 they entered the rolling window and
    # bool(None) serialised them to the page as misses.
    hist_records = [r for r in records if r.get("date", "") < today_str
                    and not r.get("dnp") and isinstance(r.get("hit"), bool)]

    return hit_rate_chart(hist_records)


def hit_rate_chart(hist_records: List[Dict]) -> Dict:
    """Rolling hit-rate chart from date-ordered {date, hit} rows (props, and
    alt lines since Dec 26 2026). Same canvas and window as the page's JS."""
    empty = {"has_data": False, "hist_records_json": "[]"}
    if len(hist_records) < 3:
        return empty

    # ── Rolling hit rate (window=20, show from prop 3 onwards) ───────────────
    WINDOW   = 20
    MIN_SHOW = 3
    wr_series: List[Dict] = []
    for i in range(MIN_SHOW - 1, len(hist_records)):
        window = hist_records[max(0, i - WINDOW + 1): i + 1]
        hits   = sum(1 for r in window if r.get("hit"))
        rate   = hits / len(window) * 100
        wr_series.append({"i": i, "rate": round(rate, 1)})

    if not wr_series:
        return empty

    n          = len(hist_records)
    wr_coords  = [(_sx(p["i"], n), _sy(p["rate"], 0, 100)) for p in wr_series]
    wr_points  = _points_str(wr_coords)
    ref50_y    = round(_sy(50, 0, 100), 1)

    wr_y_labels = [
        {"y": round(_sy(100, 0, 100), 1), "val": "100%"},
        {"y": round(_sy(50,  0, 100), 1), "val":  "50%"},
        {"y": round(_sy(0,   0, 100), 1), "val":   "0%"},
    ]

    # X-axis: first, mid, last date labels
    x_labels = [{"x": round(_sx(0, n), 1), "val": hist_records[0].get("date", "")[5:]}]
    if n > 2:
        mid = n // 2
        x_labels.append({"x": round(_sx(mid, n), 1), "val": hist_records[mid].get("date", "")[5:]})
    x_labels.append({"x": round(_sx(n - 1, n), 1), "val": hist_records[-1].get("date", "")[5:]})

    # Serialize hist records for JS live update baseline (minimal fields)
    import json as _json
    hist_json = _json.dumps([
        {"date": r.get("date", ""), "hit": bool(r.get("hit"))}
        for r in hist_records
    ])

    return {
        "has_data":          True,
        "total":             n,
        "svg_w":             _SVG_W,
        "svg_h":             _SVG_H,
        "pad_l":             _PAD_L,
        "wr_points":         wr_points,
        "ref50_y":           ref50_y,
        "wr_y_labels":       wr_y_labels,
        "x_labels":          x_labels,
        "hist_records_json": hist_json,
    }


def _load_prop_history() -> List[Dict]:
    if not PROP_HISTORY_PATH.exists():
        return []
    try:
        with open(PROP_HISTORY_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"Failed to load prop history: {e}")
        return []


def _append_to_prop_history(records: List[Dict]) -> None:
    PROP_HISTORY_PATH.parent.mkdir(exist_ok=True)
    try:
        with open(PROP_HISTORY_PATH, "w") as f:
            json.dump(records, f, indent=2, default=str)
        logger.info(
            f"Prop history updated → {PROP_HISTORY_PATH} ({len(records)} total records)"
        )
    except Exception as e:
        logger.error(f"Failed to write prop history: {e}")


# ---------------------------------------------------------------------------
# Watchlist settlement (NHL, IPL) — separate history, no PnL
# ---------------------------------------------------------------------------

def _load_watchlist_history() -> List[Dict]:
    if not WATCHLIST_HISTORY_PATH.exists():
        return []
    try:
        with open(WATCHLIST_HISTORY_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"Failed to load watchlist history: {e}")
        return []


def _save_watchlist_history(records: List[Dict]) -> None:
    WATCHLIST_HISTORY_PATH.parent.mkdir(exist_ok=True)
    try:
        with open(WATCHLIST_HISTORY_PATH, "w") as f:
            json.dump(records, f, indent=2, default=str)
        logger.info(f"Watchlist history updated → {WATCHLIST_HISTORY_PATH} ({len(records)} total records)")
    except Exception as e:
        logger.error(f"Failed to write watchlist history: {e}")


def _parse_score_str(score_str) -> float:
    """
    Parse a score that may be an integer, float, or cricket-style 'runs/wickets' string.
    Returns the numeric part before any slash (e.g. '182/6' → 182.0).
    """
    s = str(score_str or "0").split("/")[0].strip()
    try:
        return float(s)
    except (ValueError, TypeError):
        return 0.0


# Soccer sports whose picks are 90-minute markets (3-way ML, totals, handicaps).
# Knockout games decided in extra time / penalties must be graded on the
# 90-minute score — the post-ET final settles those markets WRONG (a 1-1 game
# that finishes 2-1 in ET is a Draw for betting purposes).
_SOCCER_90MIN_SPORTS = {"MLS", "WC", "LIGAMX"}


def _soccer_90min_scores(comp: Dict, home_comp: Dict, away_comp: Dict):
    """
    Return (home_score, away_score, ok) for grading a soccer game's 90-minute
    markets. Regulation finishes pass the final score through. For games that
    went to extra time / penalties, the 90' score is recovered as the sum of
    the first two half linescores. ok=False means the game went past
    regulation but the half-by-half breakdown is unavailable — the caller must
    leave the pick PENDING rather than grade against the wrong number.
    """
    status = comp.get("status", {}) or {}
    stype  = status.get("type", {}) or {}
    detail = f"{stype.get('detail', '')} {stype.get('shortDetail', '')}".lower()
    period = status.get("period", 0) or 0
    went_et = (
        period > 2
        or "aet" in detail or "extra time" in detail
        or "pen" in detail or "shootout" in detail
    )

    h_full = _parse_score_str(home_comp.get("score", 0))
    a_full = _parse_score_str(away_comp.get("score", 0))
    if not went_et:
        return h_full, a_full, True

    def _regulation(c: Dict):
        ls = c.get("linescores") or []
        if len(ls) < 2:
            return None
        try:
            return sum(float(x.get("value", 0) or 0) for x in ls[:2])
        except (TypeError, ValueError):
            return None

    h90, a90 = _regulation(home_comp), _regulation(away_comp)
    if h90 is None or a90 is None:
        return h_full, a_full, False
    return h90, a90, True


def _summary_90min_scores(league_path: str, event_id: str):
    """Recover a soccer game's 90-minute score from ESPN's per-event SUMMARY
    endpoint. The World Cup SCOREBOARD feed omits linescores entirely (learned
    Jul 13 2026 — six R16 ET/pens games sat unsettled), but the summary
    endpoint carries per-period linescores (displayValue only). Returns
    (home_90, away_90) or None. Fail-open: any error → None → pick stays
    PENDING for manual review."""
    try:
        r = requests.get(f"{ESPN_BASE}/{league_path}/summary",
                         params={"event": event_id}, timeout=15)
        r.raise_for_status()
        comp = (r.json().get("header", {}).get("competitions") or [{}])[0]
        out = {}
        for c in comp.get("competitors", []):
            ls = c.get("linescores") or []
            if len(ls) < 2:
                return None
            total = 0.0
            for x in ls[:2]:
                v = x.get("value", x.get("displayValue"))
                total += float(v or 0)
            out[c.get("homeAway")] = total
        if "home" in out and "away" in out:
            return out["home"], out["away"]
    except Exception as e:
        logger.warning(f"summary 90' fetch failed for event {event_id}: {e}")
    return None


def _fetch_watchlist_final_scores(sport: str, game_date: date) -> Dict:
    """
    Fetch completed game scores for watchlist sports (NHL, IPL) from ESPN.
    Identical structure to _fetch_espn_final_scores but uses WATCHLIST sport paths
    and _parse_score_str to handle cricket 'runs/wickets' format.
    """
    path = ESPN_WATCHLIST_PATHS.get(sport)
    if not path:
        return {}

    # Soccer is dated by UTC on ESPN, so an evening-Pacific match rolls into the
    # next ESPN date and must be looked for there too.
    #
    # ⚠️ IT MUST BE TWO SINGLE-DATE CALLS, NOT A RANGE. ESPN's soccer
    # scoreboards return HTTP 400 for "?dates=A-B" (verified Sep 19 2026 on
    # usa.1, mex.1 and fifa.world) even though the US sports accept exactly that
    # form. The range was used here for MLS/WC, so BOTH fetched nothing at all —
    # silently, since the handler logs and returns {}, which is indistinguishable
    # from a day with no matches. LigaMX escaped only because it was never added
    # to the tuple and so used a single date.
    dates = [game_date.strftime("%Y%m%d")]
    if sport in _SOCCER_WATCHLIST:
        dates.append((game_date + timedelta(days=1)).strftime("%Y%m%d"))

    url = f"{ESPN_BASE}/{path}/scoreboard"
    events: List[Dict] = []
    for _d in dates:
        try:
            r = requests.get(url, params={"dates": _d}, timeout=15)
            r.raise_for_status()
            events.extend((r.json() or {}).get("events", []) or [])
        except Exception as e:
            logger.error(f"ESPN fetch failed ({sport}, {_d}): {e}")
    data = {"events": events}

    scores: Dict = {}
    for event in data.get("events", []):
        comps = event.get("competitions", [])
        if not comps:
            continue
        comp = comps[0]
        if not comp.get("status", {}).get("type", {}).get("completed", False):
            continue

        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home_comp = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_comp = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_name  = home_comp.get("team", {}).get("displayName", "")
        away_name  = away_comp.get("team", {}).get("displayName", "")
        home_abbr  = home_comp.get("team", {}).get("abbreviation", "")
        away_abbr  = away_comp.get("team", {}).get("abbreviation", "")
        if sport in _SOCCER_90MIN_SPORTS:
            home_score, away_score, _ok = _soccer_90min_scores(comp, home_comp, away_comp)
            if not _ok:
                # Scoreboard had no half-by-half data (WC feed omits linescores)
                # — try the per-event summary endpoint before giving up.
                _s90 = _summary_90min_scores(path, event.get("id", ""))
                if _s90 is not None:
                    home_score, away_score = _s90
                    logger.info(f"{sport} {home_name} vs {away_name}: 90' score "
                                f"recovered from summary endpoint ({away_score:.0f}-{home_score:.0f})")
                else:
                    logger.warning(
                        f"{sport} {home_name} vs {away_name}: went past regulation but 90' "
                        f"linescores unavailable — leaving unsettled (manual review)"
                    )
                    continue
        else:
            home_score = _parse_score_str(home_comp.get("score", 0))
            away_score = _parse_score_str(away_comp.get("score", 0))

        entry = {
            "home_name": home_name, "away_name": away_name,
            "home_abbr": home_abbr, "away_abbr": away_abbr,
            "home_score": home_score, "away_score": away_score,
        }
        for key in [home_name, away_name, home_abbr, away_abbr]:
            if key:
                scores[key.lower()] = entry

    logger.debug(f"ESPN {sport} {game_date}: {len(scores)//4 or len(scores)} game(s) found")
    return scores


def check_and_settle_watchlist(today: date,
                               lookback_days: int = WATCHLIST_SETTLE_LOOKBACK_DAYS) -> int:
    """
    Settle watchlist picks against ESPN final scores.

    SELF-HEALING over a window, not a single shot at yesterday. This used to
    look only at `today - 1`, so a pick that missed its ONE attempt was never
    retried and sat PENDING forever — the game not final yet at run time, a
    transient ESPN error, or a team-name mismatch were all permanent. CFB is
    the most exposed (late Saturday kickoffs), but every watchlist sport had it.

    Re-scanning is cheap and safe because settlement is keyed on
    (date, sport, pick, game) and already-settled picks are skipped, so this is
    idempotent; the only cost is one ESPN fetch per (sport, date) that still
    has something outstanding, and those are cached within a run.

    Games from TODAY are deliberately not settled — they may still be running.
    That matches the previous behaviour; same-day resolution is the nightly
    results snapshot's job.

    IPL (and other WATCHLIST_PENDING_SPORTS) are settled by
    settle_watchlist_pending() instead, which uses the rolling pending file.

    Appends new WON/LOST records to state/watchlist_history.json.
    Returns the number of newly settled picks.
    """
    from src.state.manager import load_state

    existing = _load_watchlist_history()
    settled_keys = {(r["date"], r["sport"], r["pick"], r["game"]) for r in existing}
    new_records: List[Dict] = []
    _score_cache: Dict[tuple, Dict] = {}

    # ── Watchlist sports ─────────────────────────────────────────────────────
    # TABLE-DRIVEN, not one hand-written block per sport. This was five
    # near-identical ~35-line blocks differing only in (sport, state key,
    # grader), and CFB was simply never added to the pile — so CFB picks were
    # produced and displayed but NEVER settled, and the tile sat at 0-0 forever.
    # Silent, because an unsettled sport looks exactly like a sport that has not
    # played yet. Adding a watchlist sport is now one row here.
    #
    # `grader` differs only for soccer, where a draw LOSES a team bet rather
    # than pushing, and the score is the 90-minute score.
    WATCHLIST_SETTLERS = [
        ("NHL",    "singles_display", _determine_outcome),
        ("WNBA",   "wnba_display",    _determine_outcome),
        ("CFB",    "cfb_display",     _determine_outcome),
        ("MLS",    "mls_display",     _determine_mls_outcome),
        ("WC",     "wc_display",      _determine_mls_outcome),
        ("LIGAMX", "ligamx_display",  _determine_mls_outcome),
    ]

    # Oldest first, so a backfill reads chronologically in the log.
    for _offset in range(max(1, lookback_days), 0, -1):
        _day = today - timedelta(days=_offset)
        state = load_state(_day)
        if not state:
            continue
        _day_str = _day.isoformat()

        for _sport, _state_key, _grade in WATCHLIST_SETTLERS:
            picks = [p for p in (state.get(_state_key) or [])
                     if p.get("sport") == _sport]
            # Only picks still outstanding — this is what keeps a wider window
            # from costing anything on the ordinary day where nothing is stale.
            picks = [p for p in picks
                     if (_day_str, _sport, p.get("pick", ""), p.get("game", ""))
                     not in settled_keys]
            if not picks:
                continue
            if (_sport, _day) not in _score_cache:
                _score_cache[(_sport, _day)] = _fetch_watchlist_final_scores(_sport, _day)
            scores = _score_cache[(_sport, _day)]
            for pick in picks:
                key = (_day_str, _sport,
                       pick.get("pick", ""), pick.get("game", ""))
                score_data = _find_game_score(scores, pick.get("home_team", ""),
                                              pick.get("away_team", ""))
                if not score_data:
                    logger.debug(f"{_sport} watchlist: score not found for "
                                 f"{pick.get('game')} on {_day} — will retry")
                    continue
                result = _grade(
                    pick.get("pick", ""), pick.get("bet_type", ""),
                    pick.get("home_team", ""), pick.get("away_team", ""),
                    score_data["home_score"], score_data["away_score"],
                )
                if result == "LOST_TIE":
                    result = "LOST"      # NFL tie — see _determine_outcome
                if result not in ("WON", "LOST"):
                    continue
                # Claim the key immediately so the same pick appearing in two
                # state files cannot be written twice within one run.
                settled_keys.add(key)
                new_records.append({
                    "date":            _day_str,
                    "sport":           _sport,
                    "game":            pick.get("game", ""),
                    "pick":            pick.get("pick", ""),
                    "bet_type":        pick.get("bet_type", "Moneyline"),
                    "home_team":       pick.get("home_team", ""),
                    "away_team":       pick.get("away_team", ""),
                    "edge_pct":        pick.get("edge_pct", 0),
                    "confidence":      pick.get("confidence", "MEDIUM"),
                    "model_prob_pct":  pick.get("model_prob_pct", 0),
                    "market_prob_pct": pick.get("market_prob_pct", 0),
                    "result":          result,
                })
                _late = " (late)" if _offset > 1 else ""
                logger.info(f"{_sport} watchlist settled{_late}: "
                            f"{pick.get('pick')} [{_day_str}] → {result}")

        # ── First 5 innings (MLB, watchlist probation) ──────────────────────
        # F5 picks live in singles_display with sport="MLB" but are their own
        # market family, so they settle into watchlist_history under sport "F5"
        # — an independent W-L tile that never touches MLB's budget record.
        # Graded on the 5-INNING score; if the breakdown is missing the pick is
        # left unsettled and RETRIED on a later day, which is the whole point of
        # the window: ESPN often publishes the linescore after our morning run.
        f5_picks = [p for p in (state.get("singles_display") or [])
                    if str(p.get("bet_type", "")).startswith("F5 ")
                    and (_day_str, "F5", p.get("pick", ""), p.get("game", ""))
                    not in settled_keys]
        if f5_picks:
            if ("MLB_F5", _day) not in _score_cache:
                _score_cache[("MLB_F5", _day)] = _fetch_espn_final_scores("MLB", _day)
            f5_scores = _score_cache[("MLB_F5", _day)]
            for pick in f5_picks:
                key = (_day_str, "F5", pick.get("pick", ""), pick.get("game", ""))
                sd = _find_game_score(f5_scores, pick.get("home_team", ""),
                                      pick.get("away_team", ""),
                                      commence_time=pick.get("commence_time", ""))
                if not sd or sd.get("home_f5") is None or sd.get("away_f5") is None:
                    continue
                result = _determine_f5_outcome(
                    pick.get("pick", ""), pick.get("bet_type", ""),
                    sd.get("home_name", pick.get("home_team", "")),
                    sd.get("away_name", pick.get("away_team", "")),
                    sd["home_f5"], sd["away_f5"],
                )
                if result not in ("WON", "LOST"):
                    continue
                settled_keys.add(key)
                new_records.append({
                    "date":            _day_str,
                    "sport":           "F5",
                    "game":            pick.get("game", ""),
                    "pick":            pick.get("pick", ""),
                    "bet_type":        pick.get("bet_type", "F5 Moneyline"),
                    "home_team":       pick.get("home_team", ""),
                    "away_team":       pick.get("away_team", ""),
                    "edge_pct":        pick.get("edge_pct", 0),
                    "confidence":      pick.get("confidence", "MEDIUM"),
                    "model_prob_pct":  pick.get("model_prob_pct", 0),
                    "market_prob_pct": pick.get("market_prob_pct", 0),
                    "result":          result,
                })
                _late = " (late)" if _offset > 1 else ""
                logger.info(f"F5 watchlist settled{_late}: {pick.get('pick')} "
                            f"({pick.get('bet_type')}) [{_day_str}] → {result}")


    if new_records:
        _save_watchlist_history(existing + new_records)

    return len(new_records)


# ---------------------------------------------------------------------------
# Rolling pending watchlist — for leagues whose games finish after the
# morning run (IPL starts at 7am PST, ends ~11am; run is at 9am PST).
# ---------------------------------------------------------------------------

def _load_watchlist_pending() -> List[Dict]:
    """Load the rolling pending pick list from state/watchlist_pending.json."""
    if not WATCHLIST_PENDING_PATH.exists():
        return []
    try:
        with open(WATCHLIST_PENDING_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"Failed to load watchlist pending: {e}")
        return []


def _save_watchlist_pending(records: List[Dict]) -> None:
    """Persist the rolling pending pick list."""
    WATCHLIST_PENDING_PATH.parent.mkdir(exist_ok=True)
    try:
        with open(WATCHLIST_PENDING_PATH, "w") as f:
            json.dump(records, f, indent=2, default=str)
        logger.info(
            f"Watchlist pending saved → {WATCHLIST_PENDING_PATH} "
            f"({len(records)} unsettled pick(s))"
        )
    except Exception as e:
        logger.error(f"Failed to write watchlist pending: {e}")


def load_watchlist_pending() -> List[Dict]:
    """Public accessor — load the rolling pending list (called from main.py)."""
    return _load_watchlist_pending()


def save_watchlist_pending(records: List[Dict]) -> None:
    """Public accessor — persist the rolling pending list (called from main.py)."""
    _save_watchlist_pending(records)


def _settle_ipl_pick(pick: Dict, game_date: date) -> Optional[tuple]:
    """
    Determine WON/LOST for an IPL pending pick.

    Primary source: Cricbuzz completed match list (accurate, has full status strings).
    Fallback:       ESPN cricket/8048 scoreboard (updates faster — often has results
                    before Cricbuzz adds the match to its completed list).

    Returns (result, match_summary) or None if the match is not yet final.
    """
    try:
        from src.data.ipl_stats import get_ipl_completed_matches, normalize
    except Exception as e:
        logger.error(f"IPL settlement: could not import ipl_stats: {e}")
        return None

    home_team = pick.get("home_team", "")
    away_team = pick.get("away_team", "")
    our_pick  = pick.get("pick", "")

    norm_home = normalize(home_team)
    norm_away = normalize(away_team)
    norm_pick = normalize(our_pick)

    # ── Primary: Cricbuzz ────────────────────────────────────────────────────
    try:
        completed = get_ipl_completed_matches(game_date)
    except Exception as e:
        logger.error(f"IPL settlement: Cricbuzz fetch failed: {e}")
        completed = []

    for m in completed:
        # Guard: only consider matches whose UTC date matches game_date
        try:
            m_date = datetime.fromtimestamp(
                m.get("start_ms", 0) / 1000, tz=timezone.utc
            ).date()
        except Exception:
            m_date = None

        if m_date != game_date:
            continue

        t1 = normalize(m.get("team1", ""))
        t2 = normalize(m.get("team2", ""))
        if (t1 == norm_home and t2 == norm_away) or (t1 == norm_away and t2 == norm_home):
            winner = m.get("winner")
            if winner is None:
                return None  # tie / no result
            result = "WON" if normalize(winner) == norm_pick else "LOST"
            return (result, m.get("match_summary", ""))

    # ── Fallback: ESPN cricket/8048 scoreboard ───────────────────────────────
    # ESPN updates faster than Cricbuzz for same-day matches.  The JS client
    # already uses this endpoint; the Python path was previously blocked because
    # cricket/ipl returns 404, but cricket/8048 (IPL series ID) works fine.
    logger.debug(f"IPL settlement: Cricbuzz had no match for {game_date} — trying ESPN cricket/8048")
    try:
        date_str = game_date.strftime("%Y%m%d")
        url = f"{ESPN_BASE}/cricket/8048/scoreboard"
        r = requests.get(url, params={"dates": date_str}, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.error(f"IPL settlement: ESPN cricket/8048 fetch failed: {e}")
        return None

    def _tok(s: str) -> set:
        """Lowercase word tokens for fuzzy team matching."""
        return set(s.lower().split())

    for event in data.get("events", []):
        comp0 = (event.get("competitions") or [{}])[0]
        status = event.get("status", {})
        state  = status.get("type", {}).get("state", "")
        summary = status.get("summary", "") or status.get("type", {}).get("detail", "")

        if state != "post":
            continue
        # Only trust a final result — "won by" only appears in the match result,
        # not during an innings break.
        if "won by" not in summary.lower() and "no result" not in summary.lower():
            continue

        competitors = comp0.get("competitors", [])
        if len(competitors) < 2:
            continue

        espn_teams = [
            {
                "name":   (c.get("team") or {}).get("displayName", ""),
                "winner": bool(c.get("winner")),
            }
            for c in competitors
        ]

        # Match this event to our pick by team name overlap
        names = [t["name"] for t in espn_teams]
        home_match = any(norm_home.lower() in n.lower() or n.lower() in norm_home.lower() for n in names)
        away_match = any(norm_away.lower() in n.lower() or n.lower() in norm_away.lower() for n in names)
        if not (home_match and away_match):
            continue

        winner_team = next((t for t in espn_teams if t["winner"]), None)
        if winner_team is None:
            return None

        wn = winner_team["name"]
        result = "WON" if (norm_pick.lower() in wn.lower() or wn.lower() in norm_pick.lower()) else "LOST"
        logger.info(f"IPL settlement via ESPN fallback: {pick.get('pick')} → {result} ({summary})")
        return (result, summary)

    return None  # match not yet final in either source


def load_watchlist_today_settled(sport: str, today: date) -> List[Dict]:
    """
    Return today's settled watchlist picks for a given sport.
    Used by main.py to include same-day settled results in the display.
    """
    records = _load_watchlist_history()
    return [r for r in records if r.get("sport") == sport and r.get("date") == today.isoformat()]


def settle_watchlist_pending(now_utc: datetime) -> int:
    """
    Attempt to settle any pending watchlist picks whose games should now be final.

    A pick is eligible for settlement when:
        commence_time + WATCHLIST_PENDING_SPORTS[sport] hours < now_utc

    Uses ESPN scoreboard (completed=True gate) to confirm the game is final.
    Also checks the calendar day after the game date in case a match ran past midnight.

    Settled picks are written to watchlist_history.json and removed from the
    pending list.  Picks whose games are still in progress are left untouched.

    Adding a new sport (e.g. EPL) requires only an entry in WATCHLIST_PENDING_SPORTS
    and ESPN_WATCHLIST_PATHS — no other code changes.

    Returns the count of picks newly settled this run.
    """
    # Self-heal runs unconditionally — before the early-return so it always
    # executes even when there are no pending picks to settle.
    existing = _load_watchlist_history()
    _seen_hkeys: dict = {}
    _cleaned: List[Dict] = []
    for _r in existing:
        _hk = (_r.get("date", ""), _r.get("sport", ""), _r.get("game", ""), _r.get("pick", ""))
        if _hk not in _seen_hkeys:
            _seen_hkeys[_hk] = len(_cleaned)
            _cleaned.append(_r)
        elif _r.get("result") == "LOST" and _cleaned[_seen_hkeys[_hk]].get("result") == "WON":
            _cleaned[_seen_hkeys[_hk]] = _r  # replace erroneous WON with correct LOST
    if len(_cleaned) < len(existing):
        logger.info(f"History self-heal: removed {len(existing) - len(_cleaned)} duplicate record(s)")
        _save_watchlist_history(_cleaned)
        existing = _cleaned

    pending = _load_watchlist_pending()
    if not pending:
        return 0

    settled_keys = {(r["date"], r["sport"], r["pick"], r["game"]) for r in existing}
    new_records: List[Dict] = []
    still_pending: List[Dict] = []

    for pick in pending:
        sport = pick.get("sport", "IPL")
        duration_hrs = WATCHLIST_PENDING_SPORTS.get(sport)
        if duration_hrs is None:
            # Sport not in pending system — leave it alone
            still_pending.append(pick)
            continue

        commence_str = pick.get("commence_time", "")
        try:
            commence_dt = datetime.fromisoformat(commence_str.replace("Z", "+00:00"))
        except Exception:
            logger.warning(f"Pending pick has unparseable commence_time '{commence_str}' — keeping")
            still_pending.append(pick)
            continue

        expected_end = commence_dt + timedelta(hours=duration_hrs)
        if now_utc < expected_end:
            # Game not expected to be finished yet — keep pending
            still_pending.append(pick)
            continue

        # Game should be done — resolve result
        game_date = commence_dt.date()

        match_summary = ""
        if sport == "IPL":
            # ESPN cricket/ipl returns 404 — use Cricbuzz completed match data instead
            ipl_settled = _settle_ipl_pick(pick, game_date)
            if ipl_settled is None:
                logger.debug(
                    f"IPL pending: result not final for {pick.get('game')} "
                    f"(game_date={game_date}) — retaining"
                )
                still_pending.append(pick)
                continue
            result, match_summary = ipl_settled
        else:
            scores = _fetch_watchlist_final_scores(sport, game_date)
            if not scores:
                # Try the next calendar day (covers late-finishing / rain-delayed matches)
                scores = _fetch_watchlist_final_scores(sport, game_date + timedelta(days=1))

            score_data = _find_game_score(
                scores, pick.get("home_team", ""), pick.get("away_team", "")
            )
            if not score_data:
                logger.debug(
                    f"{sport} pending: score not final for {pick.get('game')} "
                    f"(game_date={game_date}) — retaining"
                )
                still_pending.append(pick)
                continue

            result = _determine_outcome(
                pick.get("pick", ""), pick.get("bet_type", ""),
                pick.get("home_team", ""), pick.get("away_team", ""),
                score_data["home_score"], score_data["away_score"],
            )
            if result not in ("WON", "LOST"):
                still_pending.append(pick)
                continue

        key = (game_date.isoformat(), sport, pick.get("pick", ""), pick.get("game", ""))
        if key in settled_keys:
            # Already in history (e.g. from a previous run) — just drop from pending
            logger.debug(f"{sport} pending: {pick.get('pick')} already settled — removing from pending")
            continue

        new_records.append({
            "date":            game_date.isoformat(),
            "sport":           sport,
            "game":            pick.get("game", ""),
            "pick":            pick.get("pick", ""),
            "bet_type":        pick.get("bet_type", "Moneyline"),
            "home_team":       pick.get("home_team", ""),
            "away_team":       pick.get("away_team", ""),
            "edge_pct":        pick.get("edge_pct", 0),
            "confidence":      pick.get("confidence", "MEDIUM"),
            "model_prob_pct":  pick.get("model_prob_pct", 0),
            "market_prob_pct": pick.get("market_prob_pct", 0),
            "result":          result,
            "match_summary":   match_summary,
        })
        settled_keys.add(key)
        logger.info(f"{sport} pending pick settled: {pick.get('pick')} → {result}")

    if new_records:
        _save_watchlist_history(existing + new_records)

    _save_watchlist_pending(still_pending)
    return len(new_records)


def load_watchlist_performance() -> Dict[str, Dict]:
    """
    Returns {sport: {won, lost, total, win_rate_pct}} for NHL and IPL.
    Used by generator.py to populate the watchlist tracking tiles.

    Deduplicates by (date, game) before counting so that a history file
    containing multiple records for the same game (e.g. from a buggy
    settlement followed by a manual correction) is counted correctly.
    When duplicates exist the LOST record takes precedence over WON.
    """
    records = _load_watchlist_history()
    result: Dict[str, Dict] = {}
    # DERIVED, not hand-listed. CFB settled 8 picks into the history and still
    # showed an empty tile because it was never added to this tuple — the third
    # hand-maintained sport list in the same path. Take the registry's
    # watchlist sports UNION whatever the history actually contains, so a sport
    # is counted the moment it produces a settled row (and pseudo-sports like
    # F5, which have no registry entry, keep working).
    sports = {r.get("sport") for r in records if r.get("sport")}
    try:
        from src.sports.registry import REGISTRY
        # slug.upper(), NOT label: history rows key on the slug ("LIGAMX"),
        # while label is the display string ("Liga MX") and would create a
        # second, permanently-empty tile entry for the same sport.
        sports |= {e.slug.upper() for e in REGISTRY.values()
                   if not e.caps.track_in_main_history}
    except Exception:      # registry import must never break the tiles
        pass
    for sport in sorted(sports):
        subset = [r for r in records if r.get("sport") == sport and r.get("result") in ("WON", "LOST")]
        # Deduplicate: one entry per (date, game, pick) so that multiple
        # legitimate picks for the same game (ML + spread + total) are all
        # counted, while the exact same pick settled twice with different
        # results (e.g. WON from buggy run + LOST from correction) is
        # collapsed to one — LOST beats WON.
        deduped: Dict[tuple, str] = {}
        for r in subset:
            key = (r.get("date", ""), r.get("game", ""), r.get("pick", ""))
            if key not in deduped or r.get("result") == "LOST":
                deduped[key] = r.get("result", "")
        won  = sum(1 for v in deduped.values() if v == "WON")
        lost = sum(1 for v in deduped.values() if v == "LOST")
        result[sport] = {
            "won":          won,
            "lost":         lost,
            "total":        won + lost,
            "win_rate_pct": round(won / (won + lost) * 100, 1) if (won + lost) > 0 else None,
        }
    return result
