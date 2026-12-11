"""Matchup features for prop candidates — RECORDED, not yet used to select.

Added Dec 2 2026 at the user's request ("record all these things so we can
fine tune things later"). Every prop candidate that reaches the hit-rate
scorer gets these numbers stamped on it and written to the prop candidate log
(src/state/prop_log.py), whether or not it is shown.

⚠️ WHY THEY ARE LOG-ONLY FOR NOW. The Kalshi price already contains the
matchup: traders know the opponent, the pace and the blowout risk. Our
hit-rate estimate does not. So matchup data is most likely to REMOVE false
edges (cases where the market knew something we did not) rather than create
new ones. Whether it helps is an empirical question with one honest test:
among props at the SAME price, do favourable matchups hit more often than
tough ones? That needs weeks of graded candidates, made AND rejected, which
is exactly what the log collects. Until then the two candidate uses below are
computed and logged side by side, and the card is unchanged.

    Option A  `adjusted_*`  — scale each past game by a matchup multiplier
                              m = opponent x pace x role, recount the record
                              at the same line, re-apply both gates.
    Option B  `flag`        — favourable / neutral / tough, with reasons.

Every input comes from data already fetched each morning: Kalshi's own game
spread and total, the ESPN player game logs (which carry opponent, venue,
final score and minutes per game), and one ESPN injuries call per league.
Nothing here may raise into the selector: every entry point fails open to {}.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import urllib.request
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.data import player_logs

logger = logging.getLogger(__name__)

# ── Tunables (all LOG-ONLY until a checkpoint says otherwise) ────────────────

#: |spread| at which a game counts as blowout risk (starters' minutes cut).
BLOWOUT_SPREAD = {"NBA": 10.0, "NFL": 10.0, "NHL": None, "MLB": None}
#: For leagues whose spread is a fixed puck/run line, use the win probability.
BLOWOUT_WIN_PROB = {"NHL": 0.70, "MLB": 0.70}
#: Season minutes marking a starter / a bench player (NBA), for blowout risk.
STARTER_MINUTES = 26.0
BENCH_MINUTES = 20.0
#: |final margin| that made a PAST game a blowout, for the split record.
PAST_BLOWOUT_MARGIN = {"NBA": 15.0, "NFL": 17.0, "NHL": 3.0, "MLB": 5.0}
#: Shrink an opponent factor toward 1.0 with this many pseudo-games.
OPP_PRIOR_GAMES = 30.0   # legacy, no longer used — see OPP_PRIOR_EVENTS
#: ⚠️ Shrinkage is measured in EVENTS (threes, goals, points), not games
#: (changed Dec 2 2026). 35 center-games of threes is ~23 threes and was
#: shrunk as if it were as solid as 35 games of points (hundreds), so rare
#: stats read loud: centers vs MIN showed -16% threes off a 5-three gap
#: whose noise alone is +-21%. Adding this many pseudo-events at the prior
#: factor is the Poisson-gamma shrink — small totals pull hard, big ones
#: barely move.
OPP_PRIOR_EVENTS = 30.0
#: A factor only VOTES in the flag when it is beyond luck: |z| >= this, with
#: z = (actual - expected) / sqrt(expected) on the factor's own events.
FLAG_OPP_MIN_Z = 2.0
#: Clamps on the Option A multiplier and its parts.
PART_CLAMP = (0.85, 1.15)
TOTAL_CLAMP = (0.75, 1.30)
#: Option B thresholds.
FLAG_OPP = 0.06        # opponent factor beyond 1 +- this counts
FLAG_PACE = 0.04       # pace ratio beyond 1 +- this counts
FLAG_ROLE = 0.10       # last-5 minutes vs season beyond 1 +- this counts

#: Team scoring (Dec 3 2026, user request — DISPLAY ONLY, reviewed with the
#: prop_matchup_features checkpoint). In these sports the spread is a FIXED
#: ±1.5 puck/run line whatever the strength gap, so splitting the total by it
#: is meaningless (it read Oilers 4.0 of 6.5 on a 52.5% coin flip). The team's
#: share comes from the WIN PRICE instead: expected margin = SD * z(p).
FIXED_LINE_SPORTS = {"NHL", "MLB"}
MARGIN_SD = {"NHL": 2.3, "MLB": 4.3}
#: Stats that follow how much the player's TEAM scores. Rebounds/steals/blocks
#: (pace, already covered), goalie saves (the OPPONENT's shots) and pitcher Ks
#: are deliberately absent. NFL rushing counts for non-QBs only (a QB's runs
#: follow the game script, not the score).
TEAM_SCORING_STATS = {
    "NBA": {"points", "threes", "assists"},
    "NHL": {"goals", "points", "assists"},
    "NFL": {"passing_yards", "passing_tds", "receptions", "receiving_yards",
            "touchdowns", "rushing_yards", "rush_rec_yards"},
    "MLB": {"hits", "total_bases", "home_runs", "rbi", "runs"},
}
_QB_ONLY_SKIP = {"rushing_yards", "rush_rec_yards"}
#: Yardage stat -> the per-game count of the chunks it arrives in (catches,
#: carries, completions). Read only by the card's live hit chance.
YARDAGE_UNITS = {
    "receiving_yards": "receptions",
    "rushing_yards":   "rushing_attempts",
    "passing_yards":   "completions",
    "rush_rec_yards":  "touches",
}
#: |ratio - 1| below this reads as "about usual" on the card.
TEAM_SCORING_NOTABLE = 0.03

_UA = {"User-Agent": "Mozilla/5.0"}

#: Wording for the position group in the flag reasons.
_GROUP_WORDS = {
    ("NBA", "G"): "guards", ("NBA", "F"): "forwards", ("NBA", "C"): "centers",
    ("NHL", "F"): "forwards", ("NHL", "D"): "defensemen", ("NHL", "G"): "goalies",
    ("NFL", "QB"): "QBs", ("NFL", "RB"): "running backs", ("NFL", "WR"): "receivers",
    ("NFL", "TE"): "tight ends", ("MLB", "P"): "pitchers", ("MLB", "H"): "hitters",
}
_injury_cache: Dict[str, Dict[str, List[Tuple[str, str]]]] = {}
# (sport, name_key) -> {"name", "status", "type", "side", "comment", "date"}.
# Display detail for the card (Dec 5 2026, user request); the tuple lists
# above stay (name, status) because selection-side code unpacks them.
_injury_detail: Dict[Tuple[str, str], Dict[str, str]] = {}

# Stats where a proportional multiplier is meaningless (binary/derived counts).
_NO_SCALE_STATS = {"dd_categories"}


def _clamp(x: float, lo_hi: Tuple[float, float]) -> float:
    return max(lo_hi[0], min(lo_hi[1], x))


def _nick(name: str) -> str:
    return (name or "").strip().split(" ")[-1].lower()


# ── Injuries ─────────────────────────────────────────────────────────────────

def injuries(sport: str) -> Dict[str, List[Tuple[str, str]]]:
    """{team nickname: [(player name lower, status)]} from ESPN, cached per run."""
    sport = sport.upper()
    if sport in _injury_cache:
        return _injury_cache[sport]
    out: Dict[str, List[Tuple[str, str]]] = {}
    try:
        from src.data.player_logs import espn_path
        path = espn_path(sport)
        if path:
            req = urllib.request.Request(
                f"https://site.api.espn.com/apis/site/v2/sports/{path}/injuries",
                headers=_UA)
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read())
            for team in d.get("injuries") or []:
                nick = _nick(team.get("displayName") or "")
                rows = []
                for inj in team.get("injuries") or []:
                    a = inj.get("athlete") or {}
                    nm = player_logs.name_key(a.get("displayName")
                          or f"{a.get('firstName', '')} {a.get('lastName', '')}")
                    rows.append((nm, str(inj.get("status") or "")))
                    _det = inj.get("details") or {}
                    _injury_detail[(sport, nm)] = {
                        "name": a.get("displayName") or nm,
                        "status": str(inj.get("status") or ""),
                        "type": str(_det.get("type") or ""),
                        "side": str(_det.get("side") or ""),
                        "comment": str(inj.get("shortComment") or "")[:240],
                        "date": str(inj.get("date") or ""),
                    }
                if nick:
                    out[nick] = rows
    except Exception as e:
        logger.debug(f"{sport} injuries unavailable: {e}")
    _injury_cache[sport] = out
    return out


# ── Opponent factors ─────────────────────────────────────────────────────────

def _fac(f: float, n: int, expected: float, actual: float,
         dispersion: float = 1.0) -> Tuple[float, int, float, float, float]:
    """(factor, games, expected, actual, z). z says whether the RAW gap is
    beyond luck — what the flag requires before the opponent may vote. The
    variance is dispersion x expected (Poisson scaled for lumpy stats)."""
    var = max(1e-9, dispersion * expected)
    z = (actual - expected) / math.sqrt(var) if expected > 0 else 0.0
    return (round(f, 4), n, round(expected, 2), round(actual, 2), round(z, 2))


def _current_season(games: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Opponent factors use THIS season only: last season's opponents had
    different rosters. Rows without a season tag (older callers) are kept."""
    return [g for g in games if g.get("season_idx", 1) == 1]


def stat_dispersion(logs: Iterable[Any], min_games: int = 8) -> Dict[str, float]:
    """{stat: variance / mean} per player-game, the median across players.

    Threes and goals arrive one at a time (~1.0, Poisson-like); points arrive
    in 2s and 3s and swing far more (~3-5). The event-based shrink and the
    beyond-luck z are both scaled by this, so "30 pseudo-events" means the
    same amount of evidence for every stat. Floored at 1.
    """
    per: Dict[str, List[float]] = {}
    for log in logs:
        games = _current_season(getattr(log, "games", None) or [])
        if len(games) < min_games:
            continue
        stats = set()
        for g in games:
            stats.update((g.get("vals") or {}).keys())
        for st in stats:
            vals = [g["vals"][st] for g in games if st in (g.get("vals") or {})]
            if len(vals) < min_games:
                continue
            mu = statistics.mean(vals)
            if mu <= 0:
                continue
            per.setdefault(st, []).append(statistics.pvariance(vals) / mu)
    return {st: round(max(1.0, statistics.median(v)), 3) for st, v in per.items() if v}


def opponent_factors(logs: Iterable[Any], min_games: int = 8,
                     dispersion: Optional[Dict[str, float]] = None,
                     ) -> Dict[str, Dict[str, Tuple]]:
    """{stat: {opp_id: (factor, n_games)}} from every log fetched this run.

    For each opponent: (sum of what players did against them) / (sum of those
    same players' own season averages), over every logged game. A ratio of
    SUMS, so a 0-goal night for a 0.3-goal player does not count as -100%.
    Shrunk toward 1.0 with OPP_PRIOR_EVENTS pseudo-events. The players are
    whoever is on today's slate (~130 NBA), their past opponents cover the
    league, so every team gets a few hundred player-games behind it.
    """
    acc: Dict[str, Dict[str, List[float]]] = {}
    for log in logs:
        games = _current_season(getattr(log, "games", None) or [])
        if len(games) < min_games:
            continue
        stats = set()
        for g in games:
            stats.update((g.get("vals") or {}).keys())
        for st in stats:
            vals = [g["vals"][st] for g in games if st in (g.get("vals") or {})]
            if len(vals) < min_games:
                continue
            mu = statistics.mean(vals)
            if mu <= 0:
                continue
            for g in games:
                v = (g.get("vals") or {}).get(st)
                opp = g.get("opp_id")
                if v is None or not opp:
                    continue
                a = acc.setdefault(st, {}).setdefault(opp, [0.0, 0.0, 0])
                a[0] += v
                a[1] += mu
                a[2] += 1
    out: Dict[str, Dict[str, Tuple[float, int]]] = {}
    for st, by_opp in acc.items():
        for opp, (sv, smu, n) in by_opp.items():
            if smu <= 0:
                continue
            k = OPP_PRIOR_EVENTS * (dispersion or {}).get(st, 1.0)
            f = (sv + k) / (smu + k)
            out.setdefault(st, {})[opp] = _fac(f, n, smu, sv, (dispersion or {}).get(st, 1.0))
    return out


def opponent_factors_by_position(
        pairs: Iterable[Tuple[Any, Optional[str]]],
        general: Dict[str, Dict[str, Tuple]],
        min_games: int = 8,
        dispersion: Optional[Dict[str, float]] = None,
) -> Dict[str, Dict[Tuple[str, str], Tuple]]:
    """{stat: {(opp_id, group): (factor, n_games)}} — e.g. how CENTERS do vs NOP.

    Same ratio-of-sums as opponent_factors, split by the player's position
    group, but shrunk toward that opponent's GENERAL factor rather than 1.0:
    a thin split (a few center-games) stays near the team's overall number
    and only moves away as games accumulate. Built from league-wide logs
    (player_logs.league_logs) so each split has enough games to say anything.
    """
    acc: Dict[str, Dict[Tuple[str, str], List[float]]] = {}
    for log, grp in pairs:
        if not grp:
            continue
        games = _current_season(getattr(log, "games", None) or [])
        if len(games) < min_games:
            continue
        stats = set()
        for g in games:
            stats.update((g.get("vals") or {}).keys())
        for st in stats:
            vals = [g["vals"][st] for g in games if st in (g.get("vals") or {})]
            if len(vals) < min_games:
                continue
            mu = statistics.mean(vals)
            if mu <= 0:
                continue
            for g in games:
                v = (g.get("vals") or {}).get(st)
                opp = g.get("opp_id")
                if v is None or not opp:
                    continue
                a = acc.setdefault(st, {}).setdefault((opp, grp), [0.0, 0.0, 0])
                a[0] += v
                a[1] += mu
                a[2] += 1
    out: Dict[str, Dict[Tuple[str, str], Tuple[float, int]]] = {}
    for st, by in acc.items():
        for (opp, grp), (sv, smu, n) in by.items():
            if smu <= 0:
                continue
            prior = ((general.get(st) or {}).get(opp) or (1.0,))[0]
            d = (dispersion or {}).get(st, 1.0)
            k = OPP_PRIOR_EVENTS * d
            f = (sv + k * prior) / (smu + k)
            out.setdefault(st, {})[(opp, grp)] = _fac(f, n, smu, sv, d)
    return out


# ── Per-candidate features ───────────────────────────────────────────────────

def _team_lines(game: Dict[str, Any], is_home: bool,
                sport: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    sp = (game.get("spread") or {})
    tot = (game.get("total") or {})
    ml = (game.get("moneyline") or {})
    hs = sp.get("home_spread")
    if hs is not None:
        team_spread = float(hs) if is_home else -float(hs)
        out["team_spread"] = team_spread
    if tot.get("line") is not None:
        out["game_total"] = float(tot["line"])
    p = ml.get("home_prob") if is_home else ml.get("away_prob")
    if p is not None:
        out["team_win_prob"] = float(p)
    if (sport or "").upper() in FIXED_LINE_SPORTS:
        # ±1.5 puck/run line carries no strength: split by the win price.
        if out.get("game_total") is not None and out.get("team_win_prob") is not None:
            from statistics import NormalDist
            wp = min(max(out["team_win_prob"], 0.02), 0.98)
            margin = MARGIN_SD[(sport or "").upper()] * NormalDist().inv_cdf(wp)
            out["team_implied_total"] = round((out["game_total"] + margin) / 2.0, 2)
            out["team_implied_method"] = "win_prob"
    elif out.get("game_total") is not None and out.get("team_spread") is not None:
        # spread is negative for the favourite: team total = (T - s) / 2
        out["team_implied_total"] = round((out["game_total"] - out["team_spread"]) / 2.0, 2)
        out["team_implied_method"] = "spread"
    return out


#: Games with his CURRENT team needed before "usual" uses only those.
MIN_TEAM_GAMES = 5


def _team_context_games(f: Dict[str, Any], games: List[Dict[str, Any]],
                        team_id: Optional[str]) -> List[Dict[str, Any]]:
    """The games whose TEAM context (team score, game total) describes his
    current team. After a trade (Dec 3 2026: Jalen Green PHX -> NO) his old
    team's scoring is not his new team's: use only games with the current
    team once there are MIN_TEAM_GAMES of them, else all games (flagged).
    His own stat record is unaffected — that measures him, wherever he played."""
    cur = _current_season(games) or games
    if not team_id:
        return cur
    tagged = [g for g in cur if g.get("team_id")]
    other = [g for g in tagged if g["team_id"] != str(team_id)]
    if not other:
        return cur
    mine = [g for g in cur if g.get("team_id") == str(team_id)]
    f["traded"] = True
    f["games_with_team"] = len(mine)
    if len(mine) >= MIN_TEAM_GAMES:
        f["team_context"] = "current_team"
        return mine
    f["team_context"] = "includes_old_team"
    return cur


def _team_scoring(f: Dict[str, Any], cur: List[Dict[str, Any]]) -> None:
    """Tonight's expected team score vs what his team scored in HIS games."""
    exp = f.get("team_implied_total")
    if exp is None:
        return
    pts = [g["team_score"] for g in cur if g.get("team_score") is not None]
    if len(pts) < 5:
        return
    usual = statistics.mean(pts)
    f["team_scoring_expected"] = exp
    f["team_scoring_usual"] = round(usual, 2)
    if usual > 0:
        f["team_scoring_ratio"] = round(exp / usual, 4)


def _record(games: List[Dict[str, Any]], stat: str, rung: float, side: str,
            pred=None) -> Tuple[int, int]:
    h = n = 0
    for g in games:
        v = (g.get("vals") or {}).get(stat)
        if v is None or (pred is not None and not pred(g)):
            continue
        n += 1
        h += (v < rung) if side == "no" else (v >= rung)
    return h, n


def _margin_of(v: float, rung: float, side: str) -> float:
    """Room the game had over the line: >= 0 for a win, < 0 for a loss.
    Yes wins at v >= rung; No wins at v < rung, i.e. v <= ceil(rung) - 1
    for a counting stat, so a No game exactly one below the rung is 0."""
    if side == "no":
        return (math.ceil(rung - 1e-9) - 1) - v
    return v - rung


def _margins(games: List[Dict[str, Any]], stat: str, rung: float,
             side: str) -> Dict[str, Any]:
    vals = [(g.get("vals") or {}).get(stat) for g in games]
    vals = [v for v in vals if v is not None]
    if not vals:
        return {}
    ms = [_margin_of(v, rung, side) for v in vals]
    wins = [m for m in ms if m >= 0]

    def _med(xs):
        xs = sorted(xs)
        k = len(xs)
        return None if not k else (xs[k // 2] if k % 2 else (xs[k // 2 - 1] + xs[k // 2]) / 2)

    def _num(x):
        return int(x) if x is not None and float(x).is_integer() else x

    return {
        "margin_median": _num(_med(ms)),
        "margin_median_last5": _num(_med(ms[:5])),
        "on_line_wins": sum(1 for m in wins if m == 0),
        "wins_n": len(wins),
        "last10_vals": [_num(v) for v in vals[:10]],
    }


def _p_at_least(v: float, m: float, rung: float) -> float:
    """P(adjusted count >= rung) for a past game that produced `v`, under
    matchup multiplier `m`. A COUNT cannot be multiplied: 1 three x 0.95 is
    not 0.95 threes, and rounding it turned every exact-rung game into a miss
    (first live run: a 19/20 record collapsed to 38%). Instead each event is
    kept with probability m when m <= 1 (binomial thinning), and when m > 1
    Poisson(v*(m-1)) extra events are added. m = 1 reproduces the raw game.
    Non-integer stats (yards) are treated as counts of whole units.
    """
    k = int(math.ceil(rung - 1e-9))
    v = int(round(v))
    if m == 1.0:
        return 1.0 if v >= k else 0.0
    if m < 1.0:
        if v < k:
            return 0.0
        # P(Binomial(v, m) >= k)
        return sum(math.comb(v, j) * m ** j * (1 - m) ** (v - j) for j in range(k, v + 1))
    if v >= k:
        return 1.0
    lam = v * (m - 1.0)
    need = k - v
    # P(Poisson(lam) >= need)
    return 1.0 - sum(math.exp(-lam) * lam ** j / math.factorial(j) for j in range(need))


def _adjusted_hits(games: List[Dict[str, Any]], stat: str, rung: float,
                   side: str, m: float) -> Tuple[float, int]:
    """Expected hits over the log under multiplier m (fractional)."""
    h, n = 0.0, 0
    for g in games:
        v = (g.get("vals") or {}).get(stat)
        if v is None:
            continue
        n += 1
        p = _p_at_least(v, m, rung) if v < 200 else (1.0 if v * m >= rung else 0.0)
        h += (1.0 - p) if side == "no" else p
    return h, n


def candidate_features(sport: str, log: Any, row: Dict[str, Any],
                       game: Optional[Dict[str, Any]], is_home: Optional[bool],
                       opp_id: Optional[str], player_team: str, opponent: str,
                       game_date: Optional[str],
                       opp_factors: Dict[str, Dict[str, Tuple[float, int]]],
                       opp_factors_pos: Optional[Dict[str, Dict[Tuple[str, str], Tuple[float, int]]]] = None,
                       position: Optional[str] = None,
                       position_group: Optional[str] = None,
                       team_id: Optional[str] = None,
                       ) -> Dict[str, Any]:
    """Every matchup number for one candidate. Fails open to {}."""
    try:
        pf = None
        if opp_factors_pos and position_group and opp_id:
            pf = (opp_factors_pos.get(row.get("stat")) or {}).get((opp_id, position_group))
        f = _features(sport, log, row, game, is_home, opp_id, player_team,
                      opponent, game_date, opp_factors, pf, position_group,
                      team_id)
        f["position"] = position
        f["position_group"] = position_group
        st = row.get("stat")
        f["team_scoring_applies"] = bool(
            "team_scoring_ratio" in f
            and st in TEAM_SCORING_STATS.get(sport.upper(), set())
            and not (st in _QB_ONLY_SKIP and (position or "").upper() == "QB"))
        return f
    except Exception as e:
        logger.debug(f"matchup features failed for {row.get('player')}: {e}")
        return {}


def _features(sport, log, row, game, is_home, opp_id, player_team, opponent,
              game_date, opp_factors, pos_factor=None, group=None, team_id=None):
    sport = sport.upper()
    stat = row["stat"]
    rung = float(row["threshold"])
    side = str(row["side"]).lower()
    games: List[Dict[str, Any]] = list(getattr(log, "games", None) or [])
    f: Dict[str, Any] = {"is_home": is_home, "opp_id": opp_id}

    # ── Game lines (Kalshi, already priced this morning) ──
    if game and is_home is not None:
        f.update(_team_lines(game, is_home, sport))
    bs = BLOWOUT_SPREAD.get(sport)
    if bs is not None and f.get("team_spread") is not None:
        f["blowout_risk"] = abs(f["team_spread"]) >= bs
    elif BLOWOUT_WIN_PROB.get(sport) and f.get("team_win_prob") is not None:
        wp = f["team_win_prob"]
        f["blowout_risk"] = max(wp, 1 - wp) >= BLOWOUT_WIN_PROB[sport]

    # ── Schedule / rest ──
    last_et = max((g.get("date_et") or "" for g in games), default="")
    if game_date and last_et:
        try:
            rest = (date.fromisoformat(game_date) - date.fromisoformat(last_et)).days
            f["rest_days"] = rest
            f["back_to_back"] = rest <= 1
        except ValueError:
            pass

    # ── Role: minutes ──
    mins = [g["minutes"] for g in games if g.get("minutes")]
    if len(mins) >= 5:
        season = statistics.mean(mins)
        last5 = statistics.mean(mins[:5])
        f["minutes_season"] = round(season, 1)
        f["minutes_last5"] = round(last5, 1)
        if season > 0:
            f["minutes_trend"] = round(last5 / season, 3)

    ctx_games = _team_context_games(f, games, team_id)
    _team_scoring(f, ctx_games)

    # ── Pace: tonight's expected total vs the totals of his past games ──
    # (with his CURRENT team after a trade — see _team_context_games)
    totals = [g["team_score"] + g["opp_score"] for g in ctx_games
              if g.get("team_score") is not None and g.get("opp_score") is not None]
    if totals and f.get("game_total"):
        past = statistics.mean(totals)
        f["past_game_total_avg"] = round(past, 2)
        if past > 0:
            f["pace_ratio"] = round(f["game_total"] / past, 4)

    # ── Opponent: how much players beat/miss their own average vs them ──
    of = (opp_factors.get(stat) or {}).get(opp_id or "")
    if of:
        f["opp_factor"], f["opp_factor_games"] = of[0], of[1]
        if len(of) >= 5:
            f["opp_factor_expected"], f["opp_factor_actual"], f["opp_factor_z"] = of[2:5]
    # ⚠️ The factor that DRIVES Option A and the flag (user's call, Dec 2
    # 2026): the POSITION-specific one ("how do centers do vs NOP") when it
    # exists, else the general one. Both are recorded so the checkpoint can
    # still compare them. The position split is already shrunk toward the
    # team's general factor, so a thin split cannot swing the flag alone.
    if pos_factor:
        f["opp_factor_pos"], f["opp_factor_pos_games"] = pos_factor[0], pos_factor[1]
        if len(pos_factor) >= 5:
            (f["opp_factor_pos_expected"], f["opp_factor_pos_actual"],
             f["opp_factor_pos_z"]) = pos_factor[2:5]
    # Which number drives Option A and the flag:
    #   1. the POSITION split, when its OWN events are beyond luck;
    #   2. otherwise the team's GENERAL number (the position split is shrunk
    #      toward it anyway, and quoting "-16% to centers" when only the
    #      team-wide -11% is real overstates what we know — Dec 2 2026,
    #      centers vs MIN threes: centers z -1.0, team z -2.2).
    # The opponent only VOTES in the flag if the chosen number is beyond luck.
    def _sig(x):
        if not x:
            return False
        if len(x) < 5:
            return True                      # legacy tuple: no z recorded
        return abs(x[4]) >= FLAG_OPP_MIN_Z and (x[4] > 0) == (x[0] >= 1)
    if pos_factor and _sig(pos_factor):
        eff, src = pos_factor, "position"
    elif of:
        eff, src = of, "general"
    else:
        eff, src = pos_factor, "position"
    if eff:
        f["opp_factor_used"] = eff[0]
        f["opp_factor_source"] = src
        f["opp_factor_significant"] = _sig(eff)

    # ── Split records at THIS line ──
    def _put(name, hn):
        h, n = hn
        if n:
            f[f"{name}_h"], f[f"{name}_n"] = h, n
    if opp_id:
        _put("rec_vs_opp", _record(games, stat, rung, side, lambda g: g.get("opp_id") == opp_id))
    if is_home is not None:
        _put("rec_same_venue", _record(games, stat, rung, side, lambda g: g.get("home") == is_home))
    pbm = PAST_BLOWOUT_MARGIN.get(sport)
    if pbm:
        def _margin(g):
            if g.get("team_score") is None or g.get("opp_score") is None:
                return None
            return abs(g["team_score"] - g["opp_score"])
        _put("rec_blowouts", _record(games, stat, rung, side,
                                     lambda g: (_margin(g) or 0) >= pbm))
        _put("rec_close", _record(games, stat, rung, side,
                                  lambda g: _margin(g) is not None and _margin(g) < pbm))
    _put("rec_last5", _record(games[:5], stat, rung, side))
    _put("rec_last10", _record(games[:10], stat, rung, side))

    # ── Margin over the line (Dec 2 2026, user request) ──
    # The record counts a 10-point night and a 26-point night the same for a
    # 10+ rung. The margin shows how much room each game had: 0 = right on
    # the line (one unit fewer would have lost). LOGGED + SHOWN, never selects.
    f.update(_margins(games, stat, rung, side))
    # The exact values behind h/n (newest first), for the card's LIVE chance
    # (Dec 3 2026): replaying them against the time left reproduces h/(n+1)
    # at tip-off. Display only.
    try:
        _rv = list(log.series(stat)) if hasattr(log, "series") else \
            [(g.get("vals") or {}).get(stat) for g in games]
        f["record_vals"] = [int(v) if float(v).is_integer() else round(float(v), 1)
                            for v in _rv if v is not None]
    except Exception:
        pass
    # The CHUNKS a yardage stat arrives in, per game, aligned with
    # record_vals (Dec 10 2026, user request). Yards come by the catch or the
    # carry, not one at a time: thinning 42 yards as 42 independent coin flips
    # read Mack Hollins at 91% to find 5 more yards at halftime (1 catch on 3
    # targets) while Kalshi said 65%. The live chance thins these units
    # instead. Display only; absent for every non-yardage stat.
    try:
        _ustat = YARDAGE_UNITS.get(stat)
        if _ustat and f.get("record_vals") and hasattr(log, "series"):
            _yv = [v for v in log.series(stat) if v is not None]
            _uv = list(log.series(_ustat))
            if len(_uv) == len(_yv) == len(f["record_vals"]):
                f["record_units"] = [max(0, int(round(float(u)))) for u in _uv]
    except Exception:
        pass

    # ── Injuries ──
    inj = injuries(sport)
    mine = inj.get(_nick(player_team), [])
    theirs = inj.get(_nick(opponent), [])
    # Resolved against his own team's injury list (accents, Jr, "Cam"/"Cameron").
    from src.data.player_names import resolve as _resolve_name
    me, _ = _resolve_name(row["player"], [n for n, _s in mine])
    f["player_status"] = next((s for n, s in mine if n == me), None) if me else None
    f["teammates_out"] = sum(1 for n, s in mine if n != me and s.lower() == "out")
    f["teammates_out_names"] = [n for n, s in mine if n != me and s.lower() == "out"][:8]
    f["opponents_out"] = sum(1 for n, s in theirs if s.lower() == "out")
    # Card display (Dec 5 2026): his own injury-report entry and teammates out,
    # with the injury, in ESPN's own spelling. Display only, never selects.
    if me:
        _d = _injury_detail.get((sport.upper(), me))
        if _d:
            f["player_injury"] = dict(_d)
    _tm = []
    for n, s in mine:
        if n != me and s.lower() == "out":
            _d = _injury_detail.get((sport.upper(), n)) or {}
            _tm.append(_d.get("name", n) + (f" ({_d['type'].lower()})" if _d.get("type") else ""))
    f["teammates_out_detail"] = _tm[:8]

    # ── Option A: matchup-adjusted record ──
    opp_part = _clamp(f.get("opp_factor_used", 1.0), PART_CLAMP)
    pace_part = _clamp(f.get("pace_ratio", 1.0), PART_CLAMP)
    role_part = _clamp(f.get("minutes_trend", 1.0), PART_CLAMP)
    m = 1.0 if stat in _NO_SCALE_STATS else _clamp(opp_part * pace_part * role_part, TOTAL_CLAMP)
    f["adj_parts"] = {"opp": round(opp_part, 3), "pace": round(pace_part, 3),
                      "role": round(role_part, 3)}
    f["adj_multiplier"] = round(m, 4)
    # The record uses the same rows the hit-rate path counts (the log's series),
    # so an unadjusted recount reproduces h/n exactly.
    h_adj, n_adj = _adjusted_hits(games, stat, rung, side, m)
    if n_adj:
        f["adj_h"], f["adj_n"] = round(h_adj, 2), n_adj
        f["adj_model_prob"] = round(h_adj / (n_adj + 1), 4)

    # ── Option B: flag ──
    score, reasons = 0, []
    yes = side != "no"
    sgn = 1 if yes else -1

    def _vote(cond_up, cond_down, up_txt, down_txt):
        nonlocal score
        if cond_up:
            score += sgn
            reasons.append(up_txt if yes else f"{up_txt} (bad for an Under/No)")
        elif cond_down:
            score -= sgn
            reasons.append(down_txt if yes else f"{down_txt} (good for an Under/No)")

    # Blowouts cut STARTERS' minutes and hand them to the BENCH, so the vote
    # depends on role (season minutes). NFL has no minutes column: starter
    # assumed, since every NFL prop on the ladder is a starter's stat line.
    if f.get("blowout_risk") and sport in ("NBA", "NFL"):
        ms = f.get("minutes_season")
        txt = f"blowout risk (spread {f.get('team_spread'):+g})"
        if ms is not None and ms < BENCH_MINUTES:
            _vote(True, False, f"{txt} — bench minutes usually go up", "")
        elif ms is None or ms >= STARTER_MINUTES:
            _vote(False, True, "", f"{txt} — starters may sit late")
    if f.get("back_to_back") and sport in ("NBA", "NHL"):
        _vote(False, True, "", "second night of a back-to-back")
    if "opp_factor_used" in f and f.get("opp_factor_significant", True):
        of_ = f["opp_factor_used"]
        _st = stat.replace('_', ' ')
        _grp = (_GROUP_WORDS.get((sport, group), "his position")
                if f.get("opp_factor_source") == "position" else None)
        _pct = f"{(of_ - 1) * 100:+.0f}%"
        _vote(of_ >= 1 + FLAG_OPP, of_ <= 1 - FLAG_OPP,
              (f"opponent gives up {_pct} {_st} to {_grp}" if _grp
               else f"opponent gives up {_pct} {_st}"),
              (f"opponent holds {_grp}' {_st} to {_pct}" if _grp
               else f"opponent holds {_st} to {_pct}"))
    if "pace_ratio" in f:
        pr = f["pace_ratio"]
        _vote(pr >= 1 + FLAG_PACE, pr <= 1 - FLAG_PACE,
              f"faster/higher-scoring game than his usual ({(pr - 1) * 100:+.0f}%)",
              f"slower/lower-scoring game than his usual ({(pr - 1) * 100:+.0f}%)")
    if "minutes_trend" in f:
        mt = f["minutes_trend"]
        _vote(mt >= 1 + FLAG_ROLE, mt <= 1 - FLAG_ROLE,
              f"minutes up lately ({f['minutes_last5']:g} vs {f['minutes_season']:g})",
              f"minutes down lately ({f['minutes_last5']:g} vs {f['minutes_season']:g})")
    # Teammates out is RECORDED but does not vote: ESPN's list includes
    # long-term absences already reflected in his recent games, and on the
    # first live run it fired for nearly every team. A "newly out" signal
    # (absent from his last game's box score) is the version worth testing.
    if f.get("player_status") and f["player_status"].lower() in ("out", "doubtful"):
        score -= 3
        reasons.append(f"player listed {f['player_status']}")
    f["flag_score"] = score
    f["flag"] = "favourable" if score >= 1 else ("tough" if score <= -1 else "neutral")
    f["flag_reasons"] = reasons
    return f
