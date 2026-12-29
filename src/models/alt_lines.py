"""Alternate lines: price every Kalshi spread/total rung, not just the main one.

Added Dec 6 2026 at the user's request ("the system doesn't analyze alternate
bets ... similar to what the props do now"). DISPLAY-AND-LOG ONLY: nothing here
reaches the money card, the shadow log, calibration or any governor.

HOW A RUNG IS PRICED
  shape  = the MARKET's own spread of outcomes, fitted per game from the
           ladder (probit fit of rung price against rung line);
  centre = OUR model's projected total / margin (the numbers the analyzer
           already stamps into the decision log);
  P(rung) = the rung's market price + [normal CDF at our centre - normal CDF
           at the market's centre], both at the market's width; then clamped
           with the same per-market credibility cap as the main line. Only the
           DIFFERENCE of the curves is used, so the normal's misfit to
           whole-number scores cancels and agreeing with the market scores 0.

WHY THE MARKET'S WIDTH, measured Dec 6 2026 on live ladders: Kalshi implies a
wider outcome spread than our constants (NHL puck line ~2.8 vs 2.4 goals, NHL
total ~2.35 vs 2.1, NBA spread ~13 vs 12, NFL total ~12 vs 10). With our narrow
width every far rung would look mispriced in the same direction, an artefact
of the width and not an edge. Taking the width from the market leaves exactly
one disagreement, where the game lands (the same one the main line already
expresses), and lets the ladder answer the only question it adds: at WHICH
price is that disagreement worth the most?

Ranking is Kelly growth at the ASK (what the user pays), the same quality score
the props selector uses as its tie-breaker. One rung per game, market and
direction; the user's props pay rule applies too ($25 must win >= $4 after
fees, so nothing above ~85c).

Shown only where the model has shown it knows something beyond the price
(Oct 28-Dec 5 blend test, see ALT_DISPLAY_MARKETS); every other sport and
market is scored and LOGGED so the verdict can be measured for all of them.
Checkpoint: `alt_lines`.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from scipy.stats import norm

logger = logging.getLogger(__name__)

#: (sport, market) shown on the cards. Chosen from data, Dec 6 2026: the share
#: of our model's opinion worth keeping over the price alone was NHL spread
#: 0.35, NBA total 0.25, NHL total 0.20; NBA moneyline/spread and CFB were 0.
#: A property set like BUDGET_EXCLUDED_MARKETS, not a "which sports exist"
#: list: every sport with ladders is still scored and logged.
ALT_DISPLAY_MARKETS = frozenset({
    ("NBA", "Total"), ("NHL", "Spread"), ("NHL", "Total"),
    # Added Dec 6 2026 at the user's request, knowing the model has shown no
    # information beyond the price in these (CFB failed cfb_validation, MLB
    # full-game is closed, NFL is too small to tell): shown so the alt_lines
    # review measures them on the cards, not to signal confidence.
    ("NFL", "Spread"), ("NFL", "Total"), ("CFB", "Spread"),
    ("MLB", "Spread"), ("MLB", "Total"),
    # Added Dec 28 2026 at the user's request, same terms: the Dec 6 test gave
    # NBA spreads zero information beyond the price. Logged-only Dec 7-27 they
    # would have gone 52-14 (78.8% at 79.0c, ~break-even) on their own. They
    # share NBA's 5 slots and one-per-game rule with NBA totals, so some total
    # cards give way: the Dec 7-27 replay had 61-10 shown (27-5 spreads,
    # 34-5 totals) vs 46-9 totals-only, in hindsight.
    ("NBA", "Spread"),
})

ALT_MIN_EDGE = 0.03          # vs the ASK, in probability points
ALT_MIN_PRICE = 0.15         # below this, the normal tail is doing the work
# User, Dec 14 2026: alternates exist to offer HIGH-probability bets. A game
# whose only qualifying rung was Colorado -2.5 at 26c (model 29%) put a long
# shot on the card; the model must now give a shown rung at least 70%. The 3pp
# edge gate stays. Rows below the floor are still scored and logged.
ALT_MIN_PROB = 0.70
ALT_TOP_PER_SPORT = 5
_FIT_BAND = (0.05, 0.95)     # rungs used to fit the market's width


def _fit(points: List[Tuple[float, float]]) -> Optional[Tuple[float, float]]:
    """Least-squares probit fit: z = a + b*x. Returns (a, b) or None."""
    pts = [(x, norm.ppf(p)) for x, p in points if _FIT_BAND[0] < p < _FIT_BAND[1]]
    if len(pts) < 3:
        return None
    n = len(pts)
    mx = sum(x for x, _ in pts) / n
    mz = sum(z for _, z in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    if sxx <= 0:
        return None
    b = sum((x - mx) * (z - mz) for x, z in pts) / sxx
    return float(mz - b * mx), float(b)


def market_total_shape(ladder: List[Dict]) -> Optional[Tuple[float, float]]:
    """(market mean total, market sd) from P(under line) = Phi((line - mu)/sd)."""
    f = _fit([(r["line"], 1.0 - r["over_prob"]) for r in ladder])
    if not f or f[1] <= 0:
        return None
    a, b = f
    return -a / b, 1.0 / b


def market_margin_shape(ladder: List[Dict]) -> Optional[Tuple[float, float]]:
    """(market mean HOME margin, sd) from P(home covers hs) = Phi((mu + hs)/sd)."""
    f = _fit([(r["home_spread"], r["home_prob"]) for r in ladder])
    if not f or f[1] <= 0:
        return None
    a, b = f
    return a / b, 1.0 / b


def _cap(sport: str, market: str) -> Optional[float]:
    try:
        from src.state.cap_state import get_current_cap
        return float(get_current_cap(sport.lower(), f"credibility_{market.lower()}"))
    except Exception:
        return None


def _clamp(q: float, mid: float, cap: Optional[float]) -> float:
    if cap is None:
        return q
    return max(mid - cap, min(mid + cap, q))


def _game_note(game) -> str:
    try:
        from src.data.game_note import label
        return label(game)
    except Exception:
        return ""


def _row(sport, game, market, side, line, raw, mid, ask, ticker, kside, cap,
         is_main, centre, mkt_centre, width) -> Dict[str, Any]:
    from src.models.prop_hit_rate import kelly_growth, meets_profit_target, prop_profit
    q = _clamp(raw, mid, cap)
    edge = (q - ask) if ask else None
    return {
        "sport": sport, "market": market, "side": side, "line": line,
        "ticker": ticker, "kalshi_side": kside,
        "game": f"{game.get('away_team','')} @ {game.get('home_team','')}",
        "home_team": game.get("home_team"), "away_team": game.get("away_team"),
        "commence_time": game.get("commence_time"),
        "game_note": _game_note(game),
        "mid": round(mid, 4), "ask": ask,
        "model_prob_raw": round(raw, 4), "model_prob": round(q, 4),
        "cap_fired": abs(q - raw) > 1e-9,
        "edge": round(edge, 4) if edge is not None else None,
        "growth": (round(kelly_growth(q, ask), 6) if ask and edge and edge > 0 else None),
        "pays": bool(ask) and meets_profit_target(ask),
        "profit_25": round(prop_profit(ask), 2) if ask else None,
        "is_main": is_main,
        "model_centre": round(float(centre), 3), "market_centre": round(float(mkt_centre), 3),
        "market_width": round(float(width), 3),
    }


def score_game(sport: str, game: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every rung of every ladder in this game dict, both sides. Never raises."""
    out: List[Dict[str, Any]] = []
    try:
        feats = ((game.get("_decision") or {}).get("features")) or {}
        if _started(game.get("commence_time")):
            return out        # an in-play ladder is not a pre-game price
        home, away = game.get("home_team"), game.get("away_team")

        tl = game.get("total_ladder") or []
        mu_k = feats.get("expected_total")
        shape = market_total_shape(tl) if tl else None
        if shape and mu_k is not None:
            mu_m, sd = shape
            cap = _cap(sport, "Total")
            main = (game.get("total") or {}).get("line")
            for r in tl:
                # Market price + the shift our centre makes. The normal curve
                # misfits integer-scored ladders by up to ~3pp at single rungs
                # (NHL fit RMS 0.02-0.03, Dec 6 2026); taking only the
                # DIFFERENCE of two equal-width curves cancels that misfit, so
                # a model that agrees with the market scores exactly zero.
                shift = float(norm.cdf(r["line"], mu_m, sd) - norm.cdf(r["line"], mu_k, sd))
                p_over = min(0.99, max(0.01, r["over_prob"] + shift))
                for side, raw, mid, ask, ks in (
                        ("Over", p_over, r["over_prob"], r.get("over_ask"), "yes"),
                        ("Under", 1 - p_over, 1 - r["over_prob"], r.get("under_ask"), "no")):
                    out.append(_row(sport, game, "Total", side, r["line"], raw, mid, ask,
                                    r.get("ticker"), ks, cap, r["line"] == main,
                                    mu_k, mu_m, sd))

        sl = game.get("spread_ladder") or []
        mg_k = feats.get("effective_margin")
        shape = market_margin_shape(sl) if sl else None
        if shape and mg_k is not None:
            mu_m, sd = shape
            cap = _cap(sport, "Spread")
            main = (game.get("spread") or {}).get("home_spread")
            for r in sl:
                hs = r["home_spread"]
                shift = float(norm.cdf((mg_k + hs) / sd) - norm.cdf((mu_m + hs) / sd))
                p_home = min(0.99, max(0.01, r["home_prob"] + shift))
                hside = r.get("home_side") or "yes"
                aside = "no" if hside == "yes" else "yes"
                for side, line, raw, mid, ask, ks in (
                        (home, hs, p_home, r["home_prob"], r.get("home_ask"), hside),
                        (away, -hs, 1 - p_home, 1 - r["home_prob"], r.get("away_ask"), aside)):
                    out.append(_row(sport, game, "Spread", side, line, raw, mid, ask,
                                    r.get("ticker"), ks, cap, hs == main,
                                    mg_k, mu_m, sd))
    except Exception as e:
        logger.warning(f"Alt-line scoring failed for {game.get('home_team')} (non-fatal): {e}")
    return out


def _started(ct: Any) -> bool:
    try:
        from datetime import datetime, timezone
        return datetime.fromisoformat(str(ct).replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    except Exception:
        return False


def _direction(r: Dict[str, Any]) -> str:
    return r["side"] if r["market"] == "Spread" else r["side"].lower()


def select(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mark qualifying rows and the shown ones in place; returns the shown rows.

    Qualifies: edge vs ask >= ALT_MIN_EDGE, model prob >= ALT_MIN_PROB (70%),
    price in [ALT_MIN_PRICE, pay cap]
    (pay cap = $25 wins >= $4, ~85c), and not the main line (the regular game
    card already prices that one).

    ⚠️ RANKED BY PROBABILITY OF WINNING, highest first (user, Dec 8 2026) — the
    props rule. It was ranked by Kelly growth Dec 6-7, which rewards the
    biggest gap between our number and the price, and those gaps live on cheap
    rungs: the card filled with 25-45c long shots when the user wanted the
    alternates most likely to win. Growth now only breaks ties. One alternate
    per GAME (not per market/direction): two rungs of one game are one view of
    that game. Top ALT_TOP_PER_SPORT per sport among ALT_DISPLAY_MARKETS.
    """
    for r in rows:
        r["qualifies"] = bool(
            r.get("ask") and r.get("edge") is not None and r["edge"] >= ALT_MIN_EDGE
            and r["ask"] >= ALT_MIN_PRICE and r.get("pays") and r.get("growth")
            and float(r.get("model_prob") or 0.0) >= ALT_MIN_PROB)
        r["shown"] = False
        r["rank"] = None

    def _key(r):
        return (round(float(r.get("model_prob") or 0.0), 6), float(r.get("growth") or 0.0))

    best: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        if (not r["qualifies"] or r.get("is_main")
                or (r["sport"], r["market"]) not in ALT_DISPLAY_MARKETS):
            continue
        k = (r["sport"], r["game"])
        if k not in best or _key(r) > _key(best[k]):
            best[k] = r
    shown: List[Dict[str, Any]] = []
    by_sport: Dict[str, List[Dict[str, Any]]] = {}
    for r in best.values():
        by_sport.setdefault(r["sport"], []).append(r)
    for sp, lst in by_sport.items():
        lst.sort(key=_key, reverse=True)
        for i, r in enumerate(lst[:ALT_TOP_PER_SPORT], 1):
            r["shown"], r["rank"] = True, i
            shown.append(r)
    return shown
