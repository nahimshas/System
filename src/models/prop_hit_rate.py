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

  h / n            raw hit rate at that exact rung
  h / (n + 1)      the estimate we bet on — "add one miss"
  Wilson LB(z=1)   the estimate we RANK on

Adding one miss is the user's own formulation and lands within 0.002 of the
rule of succession for a perfect streak (19/19 -> 0.950 vs 0.952), so it is a
standard shrink, not an invention. It exists because 19/19 is not 100%: a
perfect record is the single most dangerous input here, since it maximises
claimed edge exactly where the sample is least able to support it.

Ranking on the LOWER BOUND rather than the point estimate is what makes
sample size count, without a separate confidence multiplier: 4/4 and 19/19
have nearly equal point estimates but very different bounds. This is the
"more games -> higher confidence" requirement, derived rather than bolted on.

────────────────────────────────────────────────────────────────────────────
⚠️ WHAT WAS MEASURED BEFORE SHIPPING THIS — READ BEFORE "IMPROVING" IT
────────────────────────────────────────────────────────────────────────────
On the live NBA board of Dec 1 2026 (425 tradable candidates, real ESPN game
logs, these exact filters):

    mean  (hit rate - Kalshi MID) = -2.43 pp
    median                        = -1.55 pp
    share with hit rate > mid     = 41%
    stdev of the gap              = 9.2 pp
    mean spread                   = 1.40c   (so this is NOT fee drag)

The season hit rate is on average WORSE than the price. The gate below then
keeps the right tail of a distribution centred at -2.4pp: with sd 9.2pp,
P(gap > +3pp) is about 28% by chance alone, which on 425 candidates is ~120
hits — more than the gate actually returns. **Every edge this module reports
is consistent with sampling noise.** Measured by tier, lesser-known players
were WORSE (-2.55pp) than stars (-1.38pp), because a bench player's hit rate
is destabilised by rotation changes the market can see and the history cannot.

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

#: Minimum edge on the betting estimate, and the hard requirement that the
#: LOWER bound also clears the price. The second is what stops a thin sample
#: from qualifying on a flattering point estimate alone.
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


def evaluate(h: int, n: int, price: float) -> Dict[str, float]:
    """The three estimates plus the edges, for one (h, n, price)."""
    hit_rate = (h / n) if n else 0.0
    p_bet = (h / (n + 1)) if n >= 0 else 0.0     # add one miss
    q = _wilson_lower(h, n)
    return {
        "hit_rate":          hit_rate,
        "model_prob":        p_bet,
        "conservative_prob": q,
        "edge":              p_bet - price,
        "score":             q - price,
    }


def _passes(ev: Dict[str, float]) -> bool:
    return ev["edge"] >= MIN_EDGE_PP and ev["score"] > 0.0


def select_props(sport: str, games: List[Dict[str, Any]], game_date: str,
                 max_picks: int, min_edge: float = 0.0) -> List[PropPick]:
    """Top `max_picks` props for `sport`, chosen by hit rate vs Kalshi price.

    `min_edge` is accepted for signature parity with the projection analyzer;
    when it is above MIN_EDGE_PP it tightens the gate, otherwise MIN_EDGE_PP
    governs. Never raises: a failure returns [] so the report still builds.
    """
    try:
        ladder = fetch_prop_ladder(sport, games, game_date)
    except Exception as e:
        logger.warning(f"{sport} prop ladder failed: {e}")
        return []
    if not ladder:
        return []

    try:
        name_ids = player_logs.slate_players(sport, game_date)
    except Exception as e:
        logger.warning(f"{sport} prop rosters failed: {e}")
        return []
    if not name_ids:
        logger.warning(f"{sport} props: no rosters resolved for {game_date}")
        return []

    gate = max(MIN_EDGE_PP, float(min_edge or 0.0))

    # Team -> last completed game, for the freshness guard. One request per
    # team on the slate, cached inside player_logs.
    team_last: Dict[str, Optional[str]] = {}
    try:
        for tid in player_logs.slate(sport, game_date).get("team_ids") or []:
            team_last[tid] = player_logs.team_last_completed(sport, tid)
    except Exception:
        team_last = {}
    newest_team_game = max([d for d in team_last.values() if d], default=None)

    # {(player, prop_type): best candidate} — the spec's only dedupe rule:
    # one rung per player-stat, so a single player cannot fill the card and a
    # single sample error cannot repeat six times on one slate.
    best: Dict[Tuple[str, str], Tuple[float, PropPick]] = {}
    seen = matched = fresh_ok = passed = 0
    gaps: List[float] = []

    for row in ladder:
        seen += 1
        aid = name_ids.get(str(row["player"]).strip().lower())
        if not aid:
            continue
        log = player_logs.game_log(sport, aid)
        if log is None:
            continue

        series = log.series(row["stat"])
        n_cur = len(series)
        if n_cur < MIN_GAMES:
            continue
        matched += 1

        # ⚠️ Freshness. A log missing the team's latest completed game is how
        # 18/18 gets published when the truth is 18/19. We compare against the
        # newest completed game anywhere on the slate, which is the strongest
        # signal available without knowing which team this player is on.
        if not player_logs.is_fresh(log, newest_team_game):
            continue
        fresh_ok += 1

        blended = 1 if n_cur >= BLEND_BELOW_GAMES else 2
        h, n = log.hits(row["stat"], row["threshold"], row["side"].lower())
        if n < MIN_GAMES:
            continue

        price = float(row["price"])
        ev = evaluate(h, n, price)
        gaps.append(ev["hit_rate"] - float(row["mid"]))
        if not (ev["edge"] >= gate and ev["score"] > 0.0):
            continue
        passed += 1

        avg = round(statistics.mean(series), 1) if series else 0.0
        pick = PropPick(
            sport=sport,
            player=row["player"],
            team=row.get("home_team") or "",
            opponent=row.get("away_team") or "",
            prop_type=row["prop_type"],
            model_line=avg,                       # the player's actual average
            market_line=row["threshold"],         # the RUNG, not a half-point
            market_prob=price,
            model_prob=round(ev["model_prob"], 4),
            edge=round(ev["edge"], 4),
            odds_display=f"{int(round(price * 100))}c",
            book="kalshi",
            confidence="HIGH" if (n >= 15 and ev["score"] >= 0.04) else "MEDIUM",
            note="",
            commence_time=row.get("commence_time") or "",
            side=row["side"],
            hit_count=h,
            games_played=n,
            hit_rate=round(ev["hit_rate"], 4),
            conservative_prob=round(ev["conservative_prob"], 4),
            price=price,
            mid_price=row["mid"],
            last_game_counted=log.last_game_date,
            seasons_blended=blended,
            depth=row.get("depth"),
            volume=row.get("volume"),
            open_interest=row.get("open_interest"),
        )
        pick.signals = [
            f"Hit {h} of {n} games at {row['threshold']:g}+ "
            f"({ev['hit_rate']*100:.0f}%)",
            f"Kalshi {row['side']} at {int(round(price*100))}c "
            f"({price*100:.0f}% implied)",
            f"Confidence-adjusted {ev['conservative_prob']*100:.0f}% "
            f"vs {price*100:.0f}% price",
        ]
        if blended == 2:
            pick.signals.append("Sample includes last season (thin this year)")

        key = (row["player"], row["prop_type"])
        prior = best.get(key)
        if prior is None or ev["score"] > prior[0]:
            best[key] = (ev["score"], pick)

    picks = [p for _s, p in sorted(best.values(), key=lambda t: -t[0])][:max_picks]

    # ⚠️ The mean gap is logged every run on purpose. It is the single number
    # that says whether this method has any business selecting picks: a board
    # whose mean (hit rate - mid) is negative means the gate is harvesting the
    # tail of noise. It measured -2.43pp on the day this shipped.
    if gaps:
        logger.info(
            f"{sport} props: {seen} ladder sides, {matched} with >={MIN_GAMES} "
            f"games, {fresh_ok} fresh, {passed} passed gate -> {len(picks)} shown "
            f"| board mean (hit rate - mid) {statistics.mean(gaps)*100:+.2f}pp"
        )
    return picks
