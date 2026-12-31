"""Prop selection by historical hit rate at the exact Kalshi rung.

Replaces the projection model as the thing that CHOOSES which props appear
(Dec 1 2026). The projection model still runs and is still logged, so the two
can be compared once there is graded data.

────────────────────────────────────────────────────────────────────────────
THE METHOD
────────────────────────────────────────────────────────────────────────────
Kalshi quotes a binary contract per threshold: "Jarrett Allen: 25+" IS
`P(points >= 25)`. So the market's probability is just its price, and the
natural comparison is how often that player has actually cleared 25 this
season.

  h / n            raw hit rate at that exact rung (logged, not used)
  h / (n + 1)      the probability we bet on — "add one miss" — the GATE
                   (vs price) AND the primary RANK key (Dec 2 2026)
  Kelly growth G   tie-breaker rank key (was the sole rank key Dec 1-2)
  Wilson LB(z=1)   logged as a diagnostic only — NOT a filter, NOT a rank key

Adding one miss is the user's own formulation and lands within 0.002 of the
rule of succession for a perfect streak (19/19 -> 0.950 vs 0.952), so it is a
standard shrink, not an invention. It exists because 19/19 is not 100%: a
perfect record is the single most dangerous input here, since it maximises
claimed edge exactly where the sample is least able to support it.

⚠️ WHY THE WILSON BOUND NO LONGER RANKS OR GATES (changed Dec 1 2026).
h/(n+1) ALREADY encodes sample size by itself, monotonically:

    8/8 -> 0.8889      19/19 -> 0.9500      40/40 -> 0.9756

so "more games -> higher confidence" needs no second mechanism. Adding one
actively broke the ordering, because for a PERFECT record the Wilson bound
collapses to exactly h/(n+1) — algebraically both are n/(n+1) when h == n —
while any record with a miss takes a further 2-6pp haircut. The result
inverted the intended order:

    19/20 -> 19/21 = 0.9048  vs  8/8 -> 8/9 = 0.8889   (h/(n+1): correct)
    19/20 ->         0.8764  vs  8/8 ->       0.8889   (Wilson: INVERTED)

An 8-game perfect streak therefore outranked a 19-of-20 record, which is
worse evidence by any reading. On the first live board this put FOUR perfect
streaks on the five-slot NBA card, every one of them pinned at 0.950. The
bound is still computed and persisted, because it is a useful diagnostic for
later analysis — it just does not decide anything.

⚠️ DEC 2 2026 — USER'S SPEC: RANK BY h/(n+1) FIRST, GROWTH SECOND.
The section below explains why growth beat edge; the user then chose the
one-miss-added probability itself as the primary key, growth breaking ties.
Do not revert to growth-only or edge — use rank_key().

⚠️ WHY KELLY GROWTH RANKS AND NOT EDGE (changed Dec 1 2026).
Edge is EV per CONTRACT, so it treats "+17pp at 78%" and "+17pp at 60%" as
equal when the second needs a far shakier claim to be true. Measured on the
same live board, the mean estimated probability of the top 5 was:

    ranked by edge           86.4%
    ranked by EV per dollar  79.1%   <- WORSE: (q-p)/p favours cheap contracts
    ranked by Kelly growth   94.0%

Note the trap in the middle row. EV per dollar looks like the truer value
measure and pulls the card toward cheap, volatile, thinner-sample rungs — the
opposite of what is wanted. G weighs edge against the bet's variance, so a 95%
pick at 78c outranks a 78% pick at 60c on a slightly smaller edge.

This is also what the method was specified to do: rank by growth to "favor
high-probability, solid-sample bets over volatile ones", and prefer deep
alternate rungs a player clears 90-100% of the time over coin-flip lines.
Ranking by edge silently undid both.

⚠️ G is computed from OUR estimate, so if that estimate is noise then G ranks
noise. It ranks it in the safer direction — fewer assumptions have to hold for
a 95% pick than a 78% one — but it does not make the edge real.

────────────────────────────────────────────────────────────────────────────
⚠️ WHAT WAS MEASURED BEFORE SHIPPING THIS — READ BEFORE "IMPROVING" IT
────────────────────────────────────────────────────────────────────────────
Live NBA board, Dec 1 2026, real ESPN game logs, these exact filters. ⚠️ WHICH
ESTIMATOR you compare against the price decides the SIGN, so both are stated
and both are logged every run:

    mean (RAW h/n        - Kalshi mid) = +1.00 pp   (n = 1,401)
    mean (SHRUNK h/(n+1) - Kalshi mid) = -2.43 pp   (earlier 4-series sample)
    stdev of the gap                   =  9.2 pp
    mean spread                        =  1.40c     (so neither is fee drag)

Read together: **the market price sits BETWEEN the raw hit rate and the
shrunk estimate.** The raw rate is marginally optimistic, the shrink
overshoots, and the gap either way is a small fraction of its own 9.2pp
dispersion. There is no systematic mispricing to harvest in either direction.

That dispersion is the real finding. With sd 9.2pp around a near-zero centre,
P(gap > +3pp) by chance alone is roughly a quarter of all candidates — and the
gate below returned 176 of 1,457 NBA candidates, well inside what noise alone
produces. **Every edge this module reports is consistent with sampling noise.**

(NBA is Yes-only since Dec 1 2026 — the broker will not accept a No order on an
NBA prop, so the ladder no longer offers those rungs. That halves the NBA
candidate pool, not the conclusion: 100 of 505 single-sided candidates still
clear the gate, the same ~20% a pure-noise board produces.)

Measured by player tier (shrunk estimator), lesser-known players were WORSE
(-2.55pp) than stars (-1.38pp): a bench player's hit rate is destabilised by
rotation changes the market can see and a season average cannot. So the
intuition that sleepy lines hide on unknown players is backwards here.

That is why props remain DISPLAY-AND-LOG-ONLY and why every field above is
persisted: the point of running this is to find out, from graded outcomes,
whether the hit rate beats the price. Until then the edges on the card are a
hypothesis, not a measurement.
"""
from __future__ import annotations

import logging
import math
import statistics
from typing import Any, Dict, List, Optional, Tuple

from src.data import player_logs
from src.data.kalshi_props import fetch_prop_ladder
from src.models.props_analyzer import PropPick

logger = logging.getLogger(__name__)

#: A rung needs at least this many games before it can be a candidate. Below
#: this the lower bound is so wide that ranking is meaningless, and the
#: add-one-miss shrink cannot rescue a 3-game sample.
MIN_GAMES = 8

#: Under this many games in the current season, last season's regular-season
#: games are appended (the spec's blend rule). Above it, current season only:
#: a player's role changes between seasons and old games are a different
#: population.
BLEND_BELOW_GAMES = 10

#: Minimum edge on the betting estimate h/(n+1) minus the price. This is the
#: ONLY probability gate: thin samples are held back by MIN_GAMES and by the
#: add-one-miss shrink itself, which is harshest exactly where n is smallest
#: (8/8 -> 0.889 while 40/40 -> 0.976). An additional lower-bound gate used to
#: sit here and was removed — it inverted the ordering it was meant to enforce.
MIN_EDGE_PP = 0.03


def _wilson_lower(h: int, n: int) -> float:
    """Wilson-style lower bound at z = 1, matching the spec's formula.

    z=1 is roughly an 84% one-sided bound — weak for the number of rungs
    scanned each day. It is used as a RANKING transform (it penalises small n
    monotonically) rather than as a significance test, which is the only
    defensible reading given no multiple-comparisons correction is applied.
    """
    if n <= 0:
        return 0.0
    return ((h + 0.5) - math.sqrt(h * (n - h) / n + 0.25)) / (n + 1)


def kelly_growth(q: float, price: float) -> float:
    """Expected log-bankroll growth of a full-Kelly stake on this contract.

    f = (q - p)/(1 - p) is the Kelly fraction for a binary contract paying $1,
    b = (1 - p)/p its net odds, and G = q·ln(1 + f·b) + (1-q)·ln(1 - f).

    Returns -inf for a non-positive edge so such a rung can never rank. This
    is a RANKING functional only — nothing is staked on props, so G is used
    as a quality score that penalises variance, not as a sizing instruction.
    """
    if not (0.0 < price < 1.0) or q <= price or q >= 1.0:
        # q >= 1 would make ln(1 - f) explode; the add-one-miss shrink keeps
        # q strictly below 1 for every real sample, so this is belt and braces.
        if q >= 1.0 and 0.0 < price < 1.0:
            q = 0.999999
        else:
            return float("-inf")
    f = (q - price) / (1.0 - price)
    b = (1.0 - price) / price
    f = min(f, 0.999999)
    try:
        return q * math.log(1.0 + f * b) + (1.0 - q) * math.log(1.0 - f)
    except ValueError:
        return float("-inf")


def _rank_tuple(model_prob, growth, adj_prob=None) -> Tuple[float, float, float]:
    """(one-miss-added prob, matchup-adjusted prob, growth) — higher is better.

    Tie-breaker order (user, Dec 6 2026): record first; among EQUAL records the
    matchup-adjusted probability (prop_matchup Option A, same h/(n+1) scale);
    growth last. A candidate without an adjusted number uses its own record
    there, i.e. it is treated as a neutral matchup. Replayed over Dec 2-6
    before shipping: 7 of 59 cards changed, out 4-3, in 6-1 (small sample).
    Making the adjusted number the PRIMARY key was tested too and was not
    better — do not promote it without the Jan 20 matchup review.
    """
    try:
        q = float(model_prob)
    except (TypeError, ValueError):
        q = 0.0
    try:
        a = float(adj_prob) if adj_prob is not None else q
    except (TypeError, ValueError):
        a = q
    try:
        g = float(growth)
    except (TypeError, ValueError):
        g = float("-inf")
    # Rounded so two equal records (15/16 vs 15/16) tie exactly and fall
    # through to the next key instead of differing in the 15th decimal place.
    return (round(q, 6), round(a, 6), g)


# Card confidence badge. DISPLAY ONLY — selects and sizes nothing.
# Dec 6 2026: banded on h/(n+1) at 93 / 90. The old rule (n >= 15 and
# edge >= 4pp) won 68.7% vs MEDIUM's 68.8% over 566 graded props — it carried
# no information.
# Dec 7 2026 (user): banded on the MATCHUP-ADJUSTED probability (prop_matchup
# Option A, same h/(n+1) scale) at 92 / 85, falling back to h/(n+1) when the
# adjusted number is missing. Unproven as a predictor — the matchup review is
# checkpoint prop_matchup_features (Jan 20 2027). Expected drift: as seasons
# lengthen, records pick up misses and more cards land in MEDIUM/LOW.
CONF_HIGH_MIN = 0.92
CONF_MEDIUM_MIN = 0.85


def confidence_label(model_prob: float) -> str:
    """HIGH / MEDIUM / LOW from a probability on the h/(n+1) scale — the
    matchup-adjusted one when available (see _card_confidence)."""
    q = round(float(model_prob or 0.0), 4)
    if q >= CONF_HIGH_MIN:
        return "HIGH"
    if q >= CONF_MEDIUM_MIN:
        return "MEDIUM"
    return "LOW"


def _card_confidence(pick) -> str:
    """The badge for one prop (PropPick or saved dict). Used by the selector
    AND the page, so a saved card re-renders with the current rule."""
    get = pick.get if isinstance(pick, dict) else (lambda k, d=None: getattr(pick, k, d))
    mu = get("matchup", None) or {}
    adj = mu.get("adj_model_prob") if isinstance(mu, dict) else None
    return confidence_label(adj if adj is not None else (get("model_prob", 0.0) or 0.0))


def rank_key(prop) -> Tuple[float, float, float]:
    """THE props ordering — higher is better. Sort with reverse=True.

    User's spec (Dec 2 2026): order by the "add one miss" probability
    h/(n+1) (stored as `model_prob`), then (Dec 6) the matchup-adjusted
    probability, then Kelly growth. This replaced
    growth-only ranking. Every place that orders props — the selector's top 5,
    the re-run merge in manager.py and the page in generator.py — goes through
    this one function; the page previously sorted by HIGH/MEDIUM then edge, a
    leftover from the projection model, and silently reordered the card.
    """
    get = prop.get if isinstance(prop, dict) else (lambda k, d=None: getattr(prop, k, d))
    mu = get("matchup", None) or {}
    adj = mu.get("adj_model_prob") if isinstance(mu, dict) else None
    return _rank_tuple(get("model_prob", 0.0), get("growth", None), adj)


def evaluate(h: int, n: int, price: float) -> Dict[str, float]:
    """The three estimates plus the edges, for one (h, n, price)."""
    hit_rate = (h / n) if n else 0.0
    p_bet = (h / (n + 1)) if n >= 0 else 0.0     # add one miss
    q = _wilson_lower(h, n)
    g = kelly_growth(p_bet, price)
    return {
        "hit_rate":          hit_rate,
        "model_prob":        p_bet,
        "conservative_prob": q,
        "edge":              p_bet - price,
        "growth":            g,
        # The RANK key (user's spec, Dec 2 2026): the "add one miss"
        # probability first, Kelly growth only to break ties. `edge` remains
        # the GATE, so the two have different jobs. Built by rank_key() so the
        # selector, the re-run merge and the page can never disagree.
        "score":             _rank_tuple(p_bet, g),
    }


def order_fees(n: int, price: float) -> float:
    """Robinhood's fees for one order of n contracts at `price` (Gold account).

    Verified on a real fill (Dec 3 2026): 30 @ $0.82 -> $0.32. Commission and
    exchange fee are each a rate x n x p(1-p), rounded UP to the cent per order;
    the commission is capped at 1c per contract. See src/config/base.py.
    """
    from src.config import (ROBINHOOD_COMMISSION_RATE, ROBINHOOD_COMMISSION_CAP,
                            EXCHANGE_FEE_RATE)
    v = n * price * (1.0 - price)
    up = lambda x: math.ceil(round(x * 100.0, 6)) / 100.0
    comm = min(up(ROBINHOOD_COMMISSION_RATE * v), round(ROBINHOOD_COMMISSION_CAP * n, 2))
    return round(comm + up(EXCHANGE_FEE_RATE * v), 2)


def prop_profit(price: float, stake: Optional[float] = None,
                commission: Optional[float] = None) -> float:
    """Profit if a `stake` dollar order at `price` wins, as the app fills it.

    The app buys the most WHOLE contracts whose cost plus fees fits in the
    stake; profit = n x $1 - (n x price + fees). `commission` (a flat
    per-contract fee) is kept for tests/what-ifs; by default the real
    Robinhood Gold fee schedule (order_fees) is used.
    """
    from src.config import PROP_TARGET_STAKE
    stake = PROP_TARGET_STAKE if stake is None else stake
    if not (0.0 < price < 1.0):
        return 0.0
    fee = ((lambda n: round(commission * n, 2)) if commission is not None
           else (lambda n: order_fees(n, price)))
    n = math.floor(stake / price + 1e-9)
    while n > 0 and n * price + fee(n) > stake + 1e-9:
        n -= 1
    return round(n - (n * price + fee(n)), 2)


def meets_profit_target(price: float) -> bool:
    """User's rule (Dec 2 2026): $25 must win at least $4 (cap ~85c)."""
    from src.config import PROP_MIN_PROFIT
    return prop_profit(price) >= PROP_MIN_PROFIT - 1e-9


def _passes(ev: Dict[str, float]) -> bool:
    return ev["edge"] >= MIN_EDGE_PP


def _orient_teams(row: Dict, player_team_name: str) -> Tuple[str, str]:
    """(player's team, opponent) for the card line.

    Kalshi's row only knows home and away. Today's cards read
    "76ers vs Grizzlies" with the PLAYER's team first, so the selector must
    say which side the player is on. Matched by the ESPN team nickname (last
    word, "Cavaliers") appearing in the Kalshi team name; unmatched falls
    back to home/away, which is the matchup and never wrong — just unordered.
    """
    home = row.get("home_team") or ""
    away = row.get("away_team") or ""
    nick = (player_team_name or "").strip().split(" ")[-1].lower()
    if nick:
        if nick in away.lower() and nick not in home.lower():
            return away, home
    return home, away


def _slate_date(games: List[Dict[str, Any]]) -> Optional[str]:
    """ET calendar date of this slate, from the Kalshi game codes themselves.

    `fetch_props` is handed no date by main.py's registry loop, and deriving
    one from commence_time would be wrong: those are UTC, so a 7pm ET tip
    rolls to tomorrow. The game code (`26DEC01INDCLE`) is already ET, which is
    how Kalshi and ESPN both schedule, so it is the authoritative source.
    Mode rather than min, so one stray code cannot move the whole slate.
    """
    from collections import Counter
    from src.data.kalshi import event_date
    seen = Counter()
    for g in games:
        d = event_date({"ticker": f"X-{g.get('game_id') or ''}"})
        if d:
            seen[d] += 1
    return seen.most_common(1)[0][0] if seen else None


def _home_flag(row: Dict, player_team_name: str) -> Optional[bool]:
    """True/False when the player's team is matched to home/away, else None.
    Unlike _orient_teams this never guesses — a wrong venue would poison the
    home/away split it feeds."""
    nick = (player_team_name or "").strip().split(" ")[-1].lower()
    if not nick:
        return None
    home = (row.get("home_team") or "").lower()
    away = (row.get("away_team") or "").lower()
    if nick in home and nick not in away:
        return True
    if nick in away and nick not in home:
        return False
    return None


def _compute_matchup(sport: str, games: List[Dict[str, Any]], game_date: Optional[str],
                     candidates: List[Dict[str, Any]], team_names: Dict[str, str],
                     player_team: Dict[str, str]) -> None:
    """Stamp c["feats"] (matchup features + Option A) on every candidate."""
    from src.models import prop_matchup

    by_game = {str(g.get("game") or g.get("game_id")): g for g in games}
    nick_to_tid = {str(n or "").strip().split(" ")[-1].lower(): tid
                   for tid, n in (team_names or {}).items()}
    # League-wide logs (every relevant player, not just tonight's) so that the
    # opponent factor — and its position split — rest on enough games. Falls
    # back to tonight's candidates' logs if the league fetch yields nothing.
    try:
        league = player_logs.league_logs(sport)
    except Exception as e:
        logger.warning(f"{sport} league-wide logs failed, using tonight's only: {e}")
        league = []
    if league:
        _all = [lg for lg, _ in league]
        disp = prop_matchup.stat_dispersion(_all, min_games=MIN_GAMES)
        opp_f = prop_matchup.opponent_factors(_all, min_games=MIN_GAMES, dispersion=disp)
        opp_f_pos = prop_matchup.opponent_factors_by_position(
            league, opp_f, min_games=MIN_GAMES, dispersion=disp)
    else:
        logs = list({id(c["log"]): c["log"] for c in candidates}.values())
        disp = prop_matchup.stat_dispersion(logs, min_games=MIN_GAMES)
        opp_f = prop_matchup.opponent_factors(logs, min_games=MIN_GAMES, dispersion=disp)
        opp_f_pos = {}

    # Kickoff weather per game (Dec 6 2026, display + log only). Open-air
    # venues only — decided by ESPN's venue.indoor flag, not a sport list.
    from src.data import game_weather
    _wx: Dict[str, Any] = {}

    for c in candidates:
        row = c["row"]
        tname = (team_names or {}).get(c.get("tid") or "", "")
        team, opp = _orient_teams(row, tname)
        is_home = _home_flag(row, tname)
        opp_nick = str(opp or "").strip().split(" ")[-1].lower()
        opp_id = nick_to_tid.get(opp_nick)
        if opp_id == c.get("tid"):
            opp_id = None
        feats = prop_matchup.candidate_features(
            sport, c["log"], row, by_game.get(str(row.get("game"))), is_home,
            opp_id, team, opp, game_date, opp_f, opp_f_pos,
            position=player_logs.position(sport, c.get("aid") or ""),
            position_group=player_logs.position_group(sport, c.get("aid") or ""),
            team_id=c.get("tid"))
        _gk = str(row.get("game"))
        if _gk not in _wx:
            _wx[_gk] = game_weather.for_game(sport, row.get("commence_time") or "",
                                             row.get("home_team") or "", row.get("away_team") or "")
        if _wx[_gk] is not None and isinstance(feats, dict):
            feats["weather"] = _wx[_gk]
        # Option A re-applies both gates to the adjusted estimate.
        if "adj_model_prob" in feats:
            q_adj = feats["adj_model_prob"]
            feats["adj_edge"] = round(q_adj - c["price"], 4)
            g_adj = kelly_growth(q_adj, c["price"])
            feats["adj_growth"] = round(g_adj, 6) if g_adj != float("-inf") else None
            feats["adj_passes"] = bool(q_adj - c["price"] >= MIN_EDGE_PP
                                       and meets_profit_target(c["price"]))
        c["feats"] = feats
        c["team_opp"] = (team, opp)


def _stamp_and_log(sport: str, games: List[Dict[str, Any]], game_date: Optional[str],
                   candidates: List[Dict[str, Any]], picks: List["PropPick"],
                   team_names: Dict[str, str], player_team: Dict[str, str]) -> None:
    from src.state import prop_log
    if not all("feats" in c for c in candidates):
        _compute_matchup(sport, games, game_date, candidates, team_names, player_team)

    shown = {(p.player, p.prop_type, p.side, float(p.market_line)): i + 1
             for i, p in enumerate(picks)}
    pick_by_key = {(p.player, p.prop_type, p.side, float(p.market_line)): p for p in picks}

    rows_out: List[Dict[str, Any]] = []
    for c in candidates:
        row, ev = c["row"], c["ev"]
        feats = c.get("feats") or {}
        team, opp = c.get("team_opp") or (None, None)
        k = (row["player"], row["prop_type"], row["side"], float(row["threshold"]))
        if k in pick_by_key:
            pick_by_key[k].matchup = feats
        rows_out.append({
            "game": row.get("game"), "commence_time": row.get("commence_time", ""),
            "player": row["player"], "team": team, "opponent": opp,
            "prop_type": row["prop_type"], "stat": row["stat"],
            "rung": float(row["threshold"]), "side": row["side"],
            "price": round(c["price"], 4), "mid": row.get("mid"),
            "spread_cents": row.get("spread_cents"),
            # Needed for Kalshi CLV (candles are fetched per ticker).
            "kalshi_ticker": row.get("kalshi_ticker"),
            "h": c["h"], "n": c["n"],
            "hit_rate": round(ev["hit_rate"], 4),
            "model_prob": round(ev["model_prob"], 4),
            "edge": round(ev["edge"], 4),
            "growth": (round(ev["growth"], 6) if ev["growth"] != float("-inf") else None),
            "profit_target": prop_profit(c["price"]),
            "passed_edge": c["passed_edge"], "passed_pay": c["passed_pay"],
            "shown": k in shown, "card_rank": shown.get(k),
            "matchup": feats,
        })
    n = prop_log.record_candidates(game_date or "", sport, rows_out)
    logger.info(f"{sport} prop candidate log: {n} candidate(s) recorded with matchup features")



def _game_key(p) -> frozenset:
    """Both teams of the prop's game — the same key for a Ravens prop and a
    Bengals prop in Ravens-Bengals. Keyed by `team` alone until Dec 31 2026,
    which split one game's five props into a "4 of" note on the Ravens and
    none on the lone Bengal."""
    get = p.get if isinstance(p, dict) else (lambda k, d=None: getattr(p, k, d))
    return frozenset(t for t in (get("team", ""), get("opponent", "")) if t)


def same_game_notes(picks, sport: str) -> None:
    """Stamp (or clear) the same-game concentration note on every pick.
    Works on PropPick objects and on the saved dicts, so the page can
    recompute it on the props it actually SHOWS (a re-run merge can change
    the set after the selector ran)."""
    from collections import Counter
    keys = [_game_key(p) for p in picks]
    per_game = Counter(k for k in keys if k)
    for p, k in zip(picks, keys):
        n = per_game.get(k, 0) if k else 0
        note = (f"{n} of today's {len(picks)} {sport} props are from this game "
                f"— correlated, not independent picks.") if n >= 3 else ""
        if isinstance(p, dict):
            p["note"] = note
        else:
            p.note = note

def select_props(sport: str, games: List[Dict[str, Any]],
                 max_picks: int, min_edge: float = 0.0,
                 game_date: Optional[str] = None) -> List[PropPick]:
    """Top `max_picks` props for `sport`, chosen by hit rate vs Kalshi price.

    `min_edge` is accepted for signature parity with the projection analyzer;
    when it is above MIN_EDGE_PP it tightens the gate, otherwise MIN_EDGE_PP
    governs. Never raises: a failure returns [] so the report still builds.
    """
    game_date = game_date or _slate_date(games)
    try:
        ladder = fetch_prop_ladder(sport, games)
    except Exception as e:
        logger.warning(f"{sport} prop ladder failed: {e}")
        return []
    if not ladder:
        return []

    try:
        name_ids = player_logs.slate_players(sport, game_date or "")
    except Exception as e:
        logger.warning(f"{sport} prop rosters failed: {e}")
        return []
    if not name_ids:
        logger.warning(f"{sport} props: no rosters resolved for {game_date}")
        return []

    gate = max(MIN_EDGE_PP, float(min_edge or 0.0))

    # Freshness: each player is judged against THEIR OWN team's most recent
    # completed game. ⚠️ Using the slate-wide newest game instead left 85 of
    # 1,440 NBA candidates and 1 of 172 NFL — teams do not share rest days.
    team_last: Dict[str, Optional[str]] = {}
    player_team: Dict[str, str] = {}
    try:
        player_team = player_logs.slate_player_teams(sport, game_date or "")
        team_names = player_logs.slate(sport, game_date or "").get("names") or {}
        for tid in player_logs.slate(sport, game_date or "").get("team_ids") or []:
            team_last[str(tid)] = player_logs.team_last_completed(sport, tid)
    except Exception:
        team_last, player_team, team_names = {}, {}, {}

    # {(player, prop_type): best candidate} — the spec's only dedupe rule:
    # one rung per player-stat, so a single player cannot fill the card and a
    # single sample error cannot repeat six times on one slate.
    best: Dict[Tuple[str, str], Tuple[Tuple[float, float, float], PropPick]] = {}
    seen = matched = fresh_ok = passed = too_pricey = 0
    candidates: List[Dict[str, Any]] = []   # every scored candidate, for the prop log
    scored: List[Tuple[Dict[str, Any], PropPick]] = []   # passed both gates
    gaps: List[float] = []
    gaps_shrunk: List[float] = []

    # ── Player-name resolution (Dec 2 2026) ──
    # Kalshi and ESPN spell names differently (accents, Jr/II/III, "Cam" vs
    # "Cameron", "Egor" vs "Yegor"). Each name is matched ONLY against the two
    # rosters in its game, through player_names.resolve(); anything still
    # unmatched is LOGGED, never silently dropped.
    from src.data.team_names import expand_city
    from src.data.player_names import name_key as _nk
    _team_by_name = {_nk(expand_city(n)): tid for tid, n in (team_names or {}).items()}
    _team_by_nick = {}
    for tid, n in (team_names or {}).items():
        _team_by_nick.setdefault(_nk(n).split(" ")[-1] if _nk(n) else "", []).append(tid)

    def _game_tids(r) -> List[str]:
        out = []
        for side in ("home_team", "away_team"):
            k = _nk(expand_city(str(r.get(side) or "")))
            tid = _team_by_name.get(k)
            if tid is None and k:
                nick = _team_by_nick.get(k.split(" ")[-1], [])
                tid = nick[0] if len(nick) == 1 else None
            if tid is not None:
                out.append(tid)
        return out if len(out) == 2 else []   # unsure -> whole slate

    _resolved: Dict[str, Tuple[Optional[str], Optional[str], str]] = {}
    unmatched: set = set()
    fuzzy_hits: Dict[str, str] = {}

    for row in ladder:
        seen += 1
        _rk = (str(row.get("game") or ""), str(row["player"]))
        if _rk not in _resolved:
            try:
                _resolved[_rk] = player_logs.resolve_player(
                    sport, game_date or "", row["player"], _game_tids(row))
            except Exception:
                _resolved[_rk] = (name_ids.get(_nk(row["player"])), None, "exact")
        aid, _res_tid, _tier = _resolved[_rk]
        if not aid:
            unmatched.add(str(row["player"]))
            continue
        if _tier not in ("exact", ""):
            fuzzy_hits[str(row["player"])] = _tier
        if _res_tid:
            player_team[_nk(row["player"])] = _res_tid
        log = player_logs.game_log(sport, aid)
        if log is None:
            continue

        series = log.series(row["stat"])
        n_cur = len(series)
        if n_cur < MIN_GAMES:
            continue
        matched += 1

        # ⚠️ Freshness. A log missing the player's team's latest completed
        # game is how 18/18 gets published when the truth is 18/19.
        _tid = player_team.get(_nk(row["player"]))
        if not player_logs.is_fresh(log, team_last.get(_tid)):
            continue
        fresh_ok += 1

        blended = 1 if n_cur >= BLEND_BELOW_GAMES else 2
        h, n = log.hits(row["stat"], row["threshold"], row["side"].lower())
        if n < MIN_GAMES:
            continue

        price = float(row["price"])
        ev = evaluate(h, n, price)
        _cand = {"row": row, "log": log, "h": h, "n": n, "ev": ev, "price": price,
                 "tid": _tid, "aid": aid, "passed_edge": False, "passed_pay": False}
        candidates.append(_cand)
        # Both estimators against the mid. Logging only one of these flipped
        # the sign of the headline number between two runs of the same
        # analysis, which is exactly how a false conclusion gets written down.
        gaps.append(ev["hit_rate"] - float(row["mid"]))
        gaps_shrunk.append(ev["model_prob"] - float(row["mid"]))
        if ev["edge"] < gate:
            continue
        _cand["passed_edge"] = True
        # "Decent pay" half of the user's rule: price low enough that $25 wins
        # >= $4. Applied AFTER the edge gate so the logged pass count still
        # says how much of the board cleared on edge alone.
        if not meets_profit_target(price):
            too_pricey += 1
            continue
        _cand["passed_pay"] = True
        passed += 1

        avg = round(statistics.mean(series), 1) if series else 0.0
        _team, _opp = _orient_teams(row, team_names.get(_tid or "", ""))
        pick = PropPick(
            sport=sport,
            player=row["player"],
            team=_team,
            opponent=_opp,
            prop_type=row["prop_type"],
            model_line=avg,                       # the player's actual average
            market_line=row["threshold"],         # the RUNG, not a half-point
            market_prob=price,
            model_prob=round(ev["model_prob"], 4),
            edge=round(ev["edge"], 4),
            odds_display=f"{int(round(price * 100))}c",
            book="kalshi",
            confidence=confidence_label(ev["model_prob"]),
            note="",
            commence_time=row.get("commence_time") or "",
            side=row["side"],
            hit_count=h,
            games_played=n,
            hit_rate=round(ev["hit_rate"], 4),
            conservative_prob=round(ev["conservative_prob"], 4),
            growth=(round(ev["growth"], 6)
                    if ev["growth"] != float("-inf") else None),
            price=price,
            mid_price=row["mid"],
            last_game_counted=log.last_game_date,
            seasons_blended=blended,
            depth=row.get("depth"),
            volume=row.get("volume"),
            open_interest=row.get("open_interest"),
            jersey=player_logs.jersey(sport, aid or ""),
            position=player_logs.position(sport, aid or "") if aid else None,
        )
        # ⚠️ Side-aware wording. For a No side, h counts games the player
        # stayed UNDER the rung, so "hit 14 of 15 at 1+" states the opposite
        # of what the bet is — and that text is what the card shows.
        _is_dd = row["prop_type"] == "Double Double"
        if _is_dd:
            _verb = "No double-double in" if row["side"] == "No" else "Double-double in"
        else:
            _verb = (f"Stayed under {row['threshold']:g} in"
                     if row["side"] == "No" else
                     f"Hit {row['threshold']:g}+ in")
        pick.signals = [
            f"{_verb} {h} of {n} games ({ev['hit_rate']*100:.0f}%)",
            f"Kalshi {row['side']} at {int(round(price*100))}c "
            f"({price*100:.0f}% implied)",
            f"With one miss added: {h} of {n + 1} = {ev['model_prob']*100:.0f}% "
            f"vs {price*100:.0f}% price",
            f"Ranked by the one-miss-added chance, then growth score "
            f"{ev['growth']:.4f}",
        ]
        if blended == 2:
            pick.signals.append("Sample includes last season (thin this year)")

        # ⚠️ The DROPDOWN. The card's teal headline only opens when the pick
        # has a narrative/context — the old projection model always wrote
        # them, this selector shipped without, so every new card rendered a
        # dead headline. The user caught it by comparing against the live
        # card. Content is what the pick actually rests on: the record, the
        # recent games, the price — not team ratings this method never reads.
        _stat_lbl = row["prop_type"].replace(" Over", "").lower()
        _rung = f"{row['threshold']:g}"
        if _is_dd:
            _stat_lbl = "categories in double digits"
            _bet = ("without a double-double" if row["side"] == "No"
                    else "with a double-double")
        else:
            _bet = (f"under {_rung} {_stat_lbl}" if row["side"] == "No"
                    else f"{_rung}+ {_stat_lbl}")
        _recent = [f"{v:g}" for v in series[:5]]
        _recent_hits = sum(
            1 for v in series[:5]
            if (v < row["threshold"] if row["side"] == "No" else v >= row["threshold"]))
        pick.narrative = (
            f"{row['player']} has {'finished' if _is_dd else 'gone'} {_bet} in {h} of {n} games "
            f"({ev['hit_rate']*100:.0f}%). Counting one extra miss to allow for "
            f"a short sample gives {ev['model_prob']*100:.0f}%, against a Kalshi "
            f"{row['side']} price of {int(round(price*100))}c — "
            f"{ev['edge']*100:+.0f}pp."
        )
        pick.context = [
            f"Market: Kalshi {row['side']} "
            f"{'double-double' if _is_dd else _rung + '+ ' + _stat_lbl} at "
            f"{int(round(price*100))}c (mid {float(row['mid'])*100:.0f}c, "
            f"spread {float(row.get('spread_cents') or 0):g}c)",
            f"Record at this line: {h}/{n} ({ev['hit_rate']*100:.0f}%) → "
            f"with one miss added {h}/{n + 1} = {ev['model_prob']*100:.0f}%",
            f"Last {len(_recent)} games: {', '.join(_recent)} {_stat_lbl} "
            f"({_recent_hits} of {len(_recent)} {'under' if row['side'] == 'No' else 'hit'})",
            f"Average: {avg:g} {_stat_lbl} per game",
            f"Growth score {ev['growth']:.3f} — tie-breaker after the one-miss-added chance",
        ]
        if log.last_game_date:
            pick.context.append(f"Includes games through {log.last_game_date}")
        if blended == 2:
            pick.context.append("Sample includes last season (thin this year)")

        scored.append((_cand, pick))

    # ── Matchup features BEFORE ranking (Dec 6 2026) ────────────────────────
    # The matchup-adjusted probability is the tie-breaker among equal records,
    # so it must exist before the top 5 is chosen. Fails open: without it every
    # candidate ties on its own record and growth decides, as before.
    _feats_ok = False
    try:
        _compute_matchup(sport, games, game_date, candidates, team_names, player_team)
        _feats_ok = True
    except Exception as e:
        logger.warning(f"{sport} prop matchup step failed (non-fatal, tie-break by growth): {e}")
    for _c, _pk in scored:
        if isinstance(_c.get("feats"), dict):
            _pk.matchup = _c["feats"]
        _pk.confidence = _card_confidence(_pk)   # badge on the adjusted %
    for _c, pick in scored:
        key = (pick.player, pick.prop_type)
        _s = rank_key(pick)
        prior = best.get(key)
        if prior is None or _s > prior[0]:
            best[key] = (_s, pick)

    # ⚠️ ONE PICK PER PLAYER. The spec's only dedupe rule is per (player,
    # stat), which on the live Dec 1 board gave Reed Sheppard three of the five
    # NBA slots — his points, rebounds and threes rungs all at ~16/18. Those
    # are not three reads, they are one read about his minutes, so a single
    # rotation surprise moves all three together. This mirrors the house rule
    # already applied to games (MAX_BUDGET_BETS_PER_GAME = 1, and one pick per
    # game on the watchlist tiles).
    ranked = sorted(best.values(), key=lambda t: t[0], reverse=True)
    picks: List[PropPick] = []
    used_players: set = set()
    for _score, pick in ranked:
        who = player_logs.name_key(pick.player)
        if who in used_players:
            continue
        used_players.add(who)
        picks.append(pick)
        if len(picks) >= max_picks:
            break

    # Starter / bench label for the card (Dec 7 2026, display only). Looked up
    # for the shown picks only, so it costs a handful of cached requests.
    try:
        from src.data.game_note import label as _gn_label
        _gby = {str(g.get("game") or g.get("game_id")): g for g in games}
        _cand_of0 = {id(_pk): _c for _c, _pk in scored}
        for _pk in picks:
            _row0 = (_cand_of0.get(id(_pk)) or {}).get("row") or {}
            _pk.game_note = _gn_label(_gby.get(str(_row0.get("game"))))
    except Exception as e:
        logger.warning(f"{sport} game-type chips failed (non-fatal): {e}")
    try:
        from src.data import player_roles
        _cand_of = {id(_pk): _c for _c, _pk in scored}
        for _pk in picks:
            _c = _cand_of.get(id(_pk)) or {}
            _pk.role = player_roles.role(sport, _c.get("aid"), _c.get("log"), _c.get("tid"))
    except Exception as e:
        logger.warning(f"{sport} starter/bench labels failed (non-fatal): {e}")

    # ── Matchup features + prop candidate log (Dec 2 2026) ──────────────────
    # LOG-ONLY: nothing below changes which props are picked or their order.
    # Every scored candidate (made and rejected) is stamped with the matchup
    # numbers and written to state/prop_log/, which is the only place a
    # rejected prop exists — and the matchup verdict needs those rows.
    try:
        _stamp_and_log(sport, games, game_date, candidates, picks,
                       team_names, player_team)
    except Exception as e:
        logger.warning(f"{sport} prop matchup/log step failed (non-fatal): {e}")

    # ⚠️ Same-game concentration note. Three of five NHL picks on the first
    # live board came from one game, every one of them a No — which is not
    # three reads, it is a single bet that the game stays low scoring. Flagged
    # rather than capped: the alternative is dropping a genuinely top-ranked
    # pick because of where it happens to sit, and props carry no money. But
    # the card must SAY so, or the tile reads as diversified when it is not.
    same_game_notes(picks, sport)

    # ⚠️ Name matching is reported every run: an unmatched player looks
    # exactly like a player with no market, which is how six accented names
    # (Dončić, Jokić, ...) went missing without a sound.
    if fuzzy_hits:
        logger.info(f"{sport} props: matched {len(fuzzy_hits)} player name(s) by spelling "
                    f"variant: " + ", ".join(f"{n} ({t})" for n, t in sorted(fuzzy_hits.items())[:12]))
    if unmatched:
        logger.warning(f"{sport} props: {len(unmatched)} Kalshi player name(s) matched NO "
                       f"roster player and were skipped: " + ", ".join(sorted(unmatched)[:15]))

    # ⚠️ The mean gap is logged every run on purpose. It is the single number
    # that says whether this method has any business selecting picks: a board
    # whose mean (hit rate - mid) is negative means the gate is harvesting the
    # tail of noise. It measured -2.43pp on the day this shipped.
    if gaps:
        logger.info(
            f"{sport} props: {seen} ladder sides, {matched} with >={MIN_GAMES} "
            f"games, {fresh_ok} fresh, {passed} passed gate (+{too_pricey} cleared edge "
            f"but pay < target) -> {len(picks)} shown "
            f"| board mean vs mid: raw {statistics.mean(gaps)*100:+.2f}pp, "
            f"shrunk {statistics.mean(gaps_shrunk)*100:+.2f}pp"
        )
    return picks
