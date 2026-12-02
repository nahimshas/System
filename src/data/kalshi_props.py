"""Player props from Kalshi order books.

⚠️ **Kalshi's ladder IS the market — this module does not translate it into a
sportsbook's Over/Under.** Kalshi lists a separate binary contract per
threshold ("Jayson Tatum: 25+"), which is exactly `P(stat >= 25)`. A
sportsbook posts one half-point line per player and charges vig around it.
Those are different objects, and pretending the ladder is a book line was the
thing to avoid: there is no single "the line" to pick, so we price EVERY rung
and let edge ranking choose, rather than inventing a line and throwing the
rest of the ladder away.

How a rung reaches the existing analyzer unchanged: `_cover_prob` computes
`P(stat > market_line)`, so a rung at N is passed as `line = N - 0.5`.
That is not a fudge — it is the continuity correction, and it is exact for the
Poisson markets (`int(N-0.5) == N-1`, and `sf(N-1) == P(X >= N)`).

Replaces the Odds API props path, which died with the paid subscription on
Oct 27 2026. The claim that Kalshi has no player markets was WRONG; all
eleven markets we model are listed and two-sided. See CLAUDE.md.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from src.data.kalshi import (_f, _game_code, _norm, enabled, event_date,
                             fetch_open_markets)

logger = logging.getLogger(__name__)

# Our prop label -> Kalshi series ticker. Verified live Oct 27 2026: every one
# of these returns open, two-sided markets. ⚠️ Keyed by the label the analyzer
# already uses (PROP_MARKET_LABEL's values) so no analyzer code changes.
#: {sport: {display label: (kalshi series ticker, player_logs stat key)}}
#:
#: ⚠️ ONE map, two consumers. The display label is what the card shows and what
#: `prop_history.json` has always keyed on; the stat key is what
#: `player_logs.STAT_COLUMNS` reads out of a game log. They were briefly going
#: to be separate maps and that is precisely the shape — two hand-written sport
#: tables that must agree — behind the worst recurring bug in this repo. A
#: series whose stat key is None is priced but has no hit-rate sample, so the
#: hit-rate selector skips it rather than guessing.
#:
#: NHL/NFL series verified live Dec 1 2026.
#:
#: ⚠️ NFL HAS TWO TOUCHDOWN PROPS, AND THEY COUNT DIFFERENT THINGS (confirmed
#: by the user, matches Kalshi's rules text):
#:   - KXNFLTD      "Touchdowns" = ANYTIME TD: the player SCORES it, rushing
#:                  or receiving (or on a return). A passing TD is NOT the
#:                  passer's — it belongs to whoever caught it.
#:   - KXNFLPASSTDS "Passing Touchdowns": the player THREW it (normally the QB).
#: Mixing them was a live bug: passing TDs were summed into "touchdowns", so a
#: QB's anytime-TD history read like a lock.
#:
#: ⚠️ Earlier I wrote that no passing-TD market existed. Wrong — I guessed the
#: ticker (KXNFLPASSTD) instead of listing the series; the real one has an S.
#: Kalshi's ticker names are not guessable, so LIST them
#: (GET /series?category=Sports) before claiming a market is absent. Same
#: trap: rushing yards is KXNFLRSHYDS, not KXNFLRUSHYDS (live, not wired yet).
PROP_SERIES: Dict[str, Dict[str, tuple]] = {
    "NBA": {
        "Points Over":   ("KXNBAPTS", "points"),
        "Rebounds Over": ("KXNBAREB", "rebounds"),
        "Assists Over":  ("KXNBAAST", "assists"),
        "Steals Over":   ("KXNBASTL", "steals"),
        "Blocks Over":   ("KXNBABLK", "blocks"),   # user-confirmed available
        "Threes Over":   ("KXNBA3PT", "threes"),
        # Bare-name contract ("Brice Sensabaugh") priced as rung 2+ on the
        # count of double-digit categories — see BINARY_RUNGS below.
        "Double Double": ("KXNBA2D",  "dd_categories"),
    },
    "MLB": {
        "Strikeouts Over":  ("KXMLBKS",  "strikeouts"),
        "Hits Over":        ("KXMLBHIT", "hits"),
        "Total Bases Over": ("KXMLBTB",  "total_bases"),
        "Home Runs Over":   ("KXMLBHR",  "home_runs"),
        "HRR Over":         ("KXMLBHRR", None),
    },
    "NHL": {
        "Goals Over":   ("KXNHLGOAL", "goals"),
        "Points Over":  ("KXNHLPTS",  "points"),
        "Assists Over": ("KXNHLAST",  "assists"),
        "Saves Over":   ("KXNHLSAVE", "saves"),     # goalies
    },
    "NFL": {
        "Passing Yards Over":   ("KXNFLPASSYDS", "passing_yards"),
        "Receptions Over":      ("KXNFLREC",     "receptions"),
        "Receiving Yards Over": ("KXNFLRECYDS",  "receiving_yards"),
        "Touchdowns Over":      ("KXNFLTD",      "touchdowns"),   # anytime TD (scored)
        "Passing TDs Over":     ("KXNFLPASSTDS", "passing_tds"),  # thrown
        "Rushing Yards Over":   ("KXNFLRSHYDS",  "rushing_yards"),
        "Rush + Rec Yards Over": ("KXNFLRRYDS",  "rush_rec_yards"),
        "Interceptions Over":   ("KXNFLPASSINT", "interceptions"),  # thrown
    },
}


#: Series whose contracts name only a player ("Brice Sensabaugh"), with no
#: rung in the subtitle. Each maps to the rung it IS on our stat: a
#: double-double is "2+ categories in double digits".
BINARY_RUNGS: Dict[str, float] = {
    "KXNBA2D": 2.0,
}

#: The user's broker lists these props, but the hit-rate method cannot
#: price them: "scores the FIRST touchdown/goal" is not in any game log —
#: it needs the play-by-play of every past game — and the Yes side trades at
#: 3-20c, far below LADDER_MIN_PRICE. Listed so the omission is a decision on
#: record, not an oversight. (User's prop list, Dec 1 2026.)
NOT_PRICEABLE_BY_HIT_RATE = {
    "NFL": ("KXNFLFIRSTTD",),
    "NHL": ("KXNHLFIRSTGOAL",),
}


def series_ticker(sport: str, label: str) -> Optional[str]:
    """Kalshi series ticker for a (sport, display label)."""
    e = (PROP_SERIES.get(sport.upper()) or {}).get(label)
    return e[0] if e else None


def stat_key(sport: str, label: str) -> Optional[str]:
    """player_logs stat key for a (sport, display label); None = no sample."""
    e = (PROP_SERIES.get(sport.upper()) or {}).get(label)
    return e[1] if e else None

# Widest two-sided quote we will call a price, in cents. Same rationale as the
# game books: an untraded contract sits at 2c/98c and a naive midpoint reads as
# a confident 50%. Props are thinner than game markets, so this bites more
# often here — on the Oct 27 sample it rejected 25% of listed contracts, almost
# all of them steals and blocks.
MAX_SPREAD_CENTS = 10.0

# A rung priced at the extremes carries no information we can bet into: the
# model would need an enormous error to disagree usefully, and the quote is
# usually stale rather than tight. Keeps "LeBron 2+ points at 99c" off the card.
MIN_PROB, MAX_PROB = 0.05, 0.95


def _mid(market: Dict) -> Optional[float]:
    """Mid of the two-sided book, or None when it is not quoted both ways."""
    b, a = _f(market.get("yes_bid_dollars")), _f(market.get("yes_ask_dollars"))
    if b is None or a is None or not (0 < b < a < 1):
        return None
    if (a - b) * 100.0 > MAX_SPREAD_CENTS:
        return None
    return round((a + b) / 2.0, 4)


def _parse_subtitle(sub: str) -> Optional[tuple[str, float]]:
    """'Jayson Tatum: 25+' -> ('Jayson Tatum', 25.0).

    ⚠️ Parsed from `yes_sub_title`, never from the ticker's player segment.
    The ticker crushes the name ('BOSJTATUM0', 'ATLNALEXANDERWALKER7') and
    carries a jersey number, so reversing it into 'Jayson Tatum' to match ESPN
    is guesswork. The subtitle is already the display name.
    """
    s = str(sub or "").strip()
    m = re.match(r"^(.+?):\s*(\d+(?:\.\d+)?)\s*\+?$", s)
    if not m:
        return None
    name = m.group(1).strip()
    try:
        thresh = float(m.group(2))
    except ValueError:
        return None
    if not name or thresh <= 0:
        return None
    return name, thresh


def _mlb_game_key(code: str) -> str:
    """MLB prop tickers carry a TIME segment the NBA ones do not.

    NBA:  KXNBAPTS-26OCT27BKNBOS      -> 26OCT27BKNBOS
    MLB:  KXMLBHRR-26OCT272000MILTB   -> 26OCT27 + MILTB, dropping the 2000.

    Without this every MLB prop fails to join its game and props look simply
    absent — the silent-empty failure mode this repo keeps relearning.
    """
    m = re.match(r"^(\d{2}[A-Z]{3}\d{2})(\d{4})?(.*)$", code)
    if not m:
        return code
    return f"{m.group(1)}{m.group(3)}"


def fetch_props_for_games(sport: str, games: List[Dict[str, Any]],
                          game_date: str) -> int:
    """Stamp `game["player_props"]` for each game, from Kalshi. Returns count.

    Shape matches what the Odds API path produced, so `nba_player_props` and
    `mlb_player_props` need no changes:

        {player_name: {prop_label: {line, market_prob, odds_display,
                                    over_price, book}}}

    ⚠️ ONE RUNG PER (player, market) reaches the analyzer — the one closest to
    a coin flip. Every rung is a real tradable contract, but handing the
    analyzer all of them would put six Tatum points picks on one card and let a
    single player's projection error repeat six times. Nearest-50% is the rung
    where the model's disagreement with the market is most likely to be real
    signal rather than tail-modelling error, which is where our sigma
    assumptions are weakest.
    """
    sport = sport.upper()
    for g in games:
        g.setdefault("player_props", {})
    if not enabled():
        return 0
    series = PROP_SERIES.get(sport) or {}
    if not series or not games:
        return 0

    is_mlb = sport == "MLB"

    def _key(code: str) -> str:
        return _mlb_game_key(code) if is_mlb else code

    by_game: Dict[str, Dict[str, Any]] = {_key(str(g.get("game_id") or "")): g
                                          for g in games}
    # {game_key: {player: {label: (dist_from_half, payload)}}}
    best: Dict[str, Dict[str, Dict[str, tuple]]] = {}
    listed = quoted = 0

    for label, (ticker, _stat) in series.items():
        try:
            markets = fetch_open_markets(ticker, max_pages=12)
        except Exception as e:
            logger.warning(f"{sport} props: {ticker} fetch failed: {e}")
            continue
        for m in markets:
            if event_date(m) != game_date:
                continue
            gk = _key(_game_code(m))
            if gk not in by_game:
                continue
            listed += 1
            parsed = _parse_subtitle(m.get("yes_sub_title"))
            if not parsed:
                continue
            player, thresh = parsed
            prob = _mid(m)
            if prob is None or not (MIN_PROB <= prob <= MAX_PROB):
                continue
            quoted += 1
            dist = abs(prob - 0.5)
            slot = best.setdefault(gk, {}).setdefault(player, {})
            if label in slot and slot[label][0] <= dist:
                continue
            slot[label] = (dist, {
                # rung N is P(stat >= N); the analyzer wants P(stat > line)
                "line":         thresh - 0.5,
                "market_prob":  prob,
                "odds_display": f"{int(round(prob * 100))}c",
                "over_price":   prob,
                "book":         "kalshi",
                "kalshi_ticker": m.get("ticker"),
                "kalshi_rung":   thresh,
            })

    total = 0
    for gk, players in best.items():
        g = by_game[gk]
        props: Dict[str, Dict[str, Any]] = {}
        for player, labels in players.items():
            props[player] = {lab: payload for lab, (_d, payload) in labels.items()}
            total += len(labels)
        g["player_props"] = props

    if listed:
        logger.info(f"{sport} props: {listed} contracts on today's games, "
                    f"{quoted} priced → {total} rungs across "
                    f"{sum(len(p) for p in best.values())} players")
    elif games:
        logger.info(f"{sport} props: Kalshi listed none for today's games")
    return total


# ---------------------------------------------------------------------------
# Full ladder, both sides  (Dec 1 2026)
#
# The function above collapses each (player, market) to ONE rung near 50% and
# hands it to the projection analyzer. The hit-rate selector needs the
# opposite: every rung, BOTH sides, with the price and the resting depth, so a
# season hit rate can be compared against the actual quote at each threshold.
#
# ⚠️ Depth is RETURNED BUT MUST NOT BE USED TO SELECT. Measured live Dec 1
# 2026: median resting size is 50 contracts for bench players, 65 mid, and 145
# for stars — so depth is a popularity proxy, and filtering on it tilts the
# card toward well-known players. At the bankroll this system runs, one
# contract is the whole position anyway, so depth constrains nothing. It is
# logged for price-confidence analysis later, nothing more. Same for volume.
# ---------------------------------------------------------------------------

#: Sides the user can actually PLACE, per sport. A side we cannot buy is not
#: a pick — it is a paper result that will never be settled against a real
#: position.
#:
#: ⚠️ NBA is Yes-only (user-verified in the app, Dec 1 2026). Kalshi's API
#: quotes `no_ask_dollars` on every NBA prop market, so nothing in the feed
#: tells us the No side is unavailable — the restriction lives in the broker's
#: order entry, one layer above the book we read. A buyable-side check can
#: therefore never be derived from the market data; it has to be stated.
#:
#: Economically a No at 65c is the same position as selling Yes at 35c, so
#: this is a venue limitation and not a modelling one. It still has to be
#: honoured here: three of the five NBA props on the Dec 1 card were No sides.
#:
#: NHL and NFL were checked in the app the same day and ARE two-sided, so the
#: restriction is NBA-specific and not a Kalshi-wide prop rule. That matters:
#: 550 of NHL's 584 candidate rungs are No sides, so banning the side outright
#: would have emptied the NHL card rather than halved it.
#:
#: Defaults to BOTH sides for any sport not listed, so adding a sport can
#: never silently lose half its ladder. Keyed by sport as a PROPERTY map (like
#: the three-way market map), not as a "which sports do we handle" list.
TRADABLE_SIDES: Dict[str, Tuple[str, ...]] = {
    "NBA": ("Yes",),
}

_BOTH_SIDES: Tuple[str, ...] = ("Yes", "No")


#: ⚠️ LOWEST RUNG THE BROKER LISTS, per series (user-verified in the app,
#: Dec 2 2026). Kalshi quotes NBA rebounds from 2+, but the user's broker menu
#: starts at 4+, so a "2+ rebounds" pick is not placeable — and, like the
#: Yes-only NBA rule above, nothing in the feed reveals it. Rungs below the
#: floor are dropped (both sides) before scoring. Property map keyed by series
#: ticker; unlisted series have no floor.
BROKER_MIN_RUNG: Dict[str, float] = {
    "KXNBAREB": 4.0,
}


def tradable_sides(sport: str) -> Tuple[str, ...]:
    """Sides we can place on `sport`. Both, unless restricted above."""
    return TRADABLE_SIDES.get(str(sport).upper(), _BOTH_SIDES)


#: Price band a rung must sit in to be a candidate. Below 55c the "edge" is
#: dominated by tail modelling; above 97c a 1c move swamps any edge we claim.
LADDER_MIN_PRICE, LADDER_MAX_PRICE = 0.55, 0.97

#: Tighter than MAX_SPREAD_CENTS on purpose: the ladder is quoted to ~1.4c on
#: the live NBA board, so 5c is still loose while excluding genuinely stale
#: rungs. A wide quote means the mid is not a considered price.
LADDER_MAX_SPREAD_CENTS = 5.0


def fetch_prop_ladder(sport: str, games: List[Dict[str, Any]],
                      game_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every tradable prop rung on `games`, both sides, as flat dicts.

    Each returned row is one BET (a rung plus a side), not one market, so a
    single Kalshi contract yields up to two rows. Returns [] rather than
    raising on any failure — props must never block a run.

    `game_date` is OPTIONAL and defaults to no date filter, because the join
    key already carries the date: a Kalshi game code is `26DEC01INDCLE`, so a
    market whose code is absent from `games` is dropped regardless. Requiring
    the caller to supply a date added a second, independent way to return an
    empty list — and "wrong date" and "no games" look identical in the logs,
    which is the silent-empty failure this repo keeps relearning.
    """
    sport = sport.upper()
    series = PROP_SERIES.get(sport) or {}
    if not enabled() or not series or not games:
        return []

    is_mlb = sport == "MLB"
    allowed_sides = tradable_sides(sport)

    def _key(code: str) -> str:
        return _mlb_game_key(code) if is_mlb else code

    by_game = {_key(str(g.get("game_id") or "")): g for g in games}
    rows: List[Dict[str, Any]] = []
    listed = priced = 0

    for label, (ticker, stat) in series.items():
        if not stat:
            continue        # priced, but no hit-rate sample exists for it
        try:
            markets = fetch_open_markets(ticker, max_pages=12)
        except Exception as e:
            logger.warning(f"{sport} prop ladder: {ticker} fetch failed: {e}")
            continue
        for m in markets:
            if game_date is not None and event_date(m) != game_date:
                continue
            gk = _key(_game_code(m))
            g = by_game.get(gk)
            if g is None:
                continue
            listed += 1
            parsed = _parse_subtitle(m.get("yes_sub_title"))
            if not parsed and ticker in BINARY_RUNGS:
                _nm = str(m.get("yes_sub_title") or "").strip()
                parsed = (_nm, BINARY_RUNGS[ticker]) if _nm else None
            if not parsed:
                continue
            player, thresh = parsed
            if thresh < BROKER_MIN_RUNG.get(ticker, 0.0):
                continue
            ya = _f(m.get("yes_ask_dollars"))
            na = _f(m.get("no_ask_dollars"))
            yb = _f(m.get("yes_bid_dollars"))
            if not ya or not na or not yb:
                continue
            spread_c = round((ya + na - 1.0) * 100.0, 1)
            if spread_c > LADDER_MAX_SPREAD_CENTS:
                continue
            priced += 1
            ymid = (ya + yb) / 2.0
            for side, price, mid, depth in (
                    ("Yes", ya, ymid,       _f(m.get("yes_ask_size_fp"))),
                    ("No",  na, 1.0 - ymid, _f(m.get("yes_bid_size_fp")))):
                if side not in allowed_sides:
                    continue
                if not (LADDER_MIN_PRICE <= price <= LADDER_MAX_PRICE):
                    continue
                rows.append({
                    "sport":         sport,
                    "game":          g.get("game") or g.get("game_id"),
                    "home_team":     g.get("home_team"),
                    "away_team":     g.get("away_team"),
                    "commence_time": g.get("commence_time") or "",
                    "player":        player,
                    "prop_type":     label,
                    "stat":          stat,
                    "threshold":     float(thresh),
                    "side":          side,
                    "price":         round(float(price), 4),
                    "mid":           round(float(mid), 4),
                    "spread_cents":  spread_c,
                    # logged only — never a selection input (see header)
                    "depth":          float(depth or 0.0),
                    "volume":         _f(m.get("volume_fp")) or 0.0,
                    "open_interest":  _f(m.get("open_interest_fp")) or 0.0,
                    "kalshi_ticker":  m.get("ticker"),
                })

    if listed:
        logger.info(f"{sport} prop ladder: {listed} contracts on today's games, "
                    f"{priced} inside {LADDER_MAX_SPREAD_CENTS:.0f}c spread "
                    f"→ {len(rows)} candidate sides "
                    f"({'/'.join(allowed_sides)} placeable)")
    return rows
