"""
CLV from Kalshi — the market we actually trade in.

WHY THIS EXISTS
  1. F5 has NO closing line at all today. The Odds API historical endpoint does
     not serve *_1st_5_innings at any price, so F5 CLV was switched off Aug 10.
     Kalshi has it, free, and retains settled markets with full candlestick
     history back past our first F5 pick — so it is BACKFILLABLE.
  2. Odds API historical CLV is ~54% of daily credit usage (~190 of ~353).
  3. Kalshi's close is the closing price of the book we buy in, not a
     sportsbook we never touch.

⚠️ APPLES-TO-APPLES IS THE WHOLE BALLGAME. The existing `clv` field is
sportsbook no-vig close minus sportsbook no-vig open. Kalshi CLV is Kalshi mid
at close minus Kalshi mid at pick. Mixing the two ends — a sportsbook open
against a Kalshi close — would fold the venue difference into the signal and
corrupt it. So Kalshi CLV is SELF-CONSISTENT (both ends from Kalshi) and is
stored in its OWN fields (kalshi_*). Nothing existing is overwritten, which
also means the calibration engine and the CLV governor keep reading exactly
what they read before until we deliberately switch them over.

Mid, not ask, is the fair-value benchmark: mid overround is ~0% while buying at
the ask costs ~1%. Execution cost is measured separately by the execution log.

Never raises. Kalshi data is free, so there is no credit budget here.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.data.kalshi import (SERIES, enabled, event_date, fetch_candles,
                             fetch_open_markets, resolve_pick, _get)

logger = logging.getLogger(__name__)

# sport -> {our market_type: kalshi series}. MLB is what we bet most; the rest
# are wired so watchlist sports get CLV too (coverage verified Aug 25 2026).
# ⚠️ A sport is only USABLE here if kalshi.TEAM_TO_KALSHI can map its team
# names to Kalshi's tokens. That map is MLB-only today, so MLB is the only
# sport actually resolved — the rest are listed because their series exist and
# were verified present, and they light up the moment a team map is added.
# Entries for unmapped sports are SKIPPED WITHOUT burning a retry attempt:
# a missing feature must not permanently mark rows unmatchable.
SPORT_SERIES: Dict[str, Dict[str, str]] = {
    "MLB": SERIES,
    "NBA":  {"Moneyline": "KXNBAGAME",  "Spread": "KXNBASPREAD",  "Total": "KXNBATOTAL"},
    "NFL":  {"Moneyline": "KXNFLGAME",  "Spread": "KXNFLSPREAD",  "Total": "KXNFLTOTAL"},
    "NHL":  {"Moneyline": "KXNHLGAME",  "Spread": "KXNHLSPREAD",  "Total": "KXNHLTOTAL"},
    "WNBA": {"Moneyline": "KXWNBAGAME", "Spread": "KXWNBASPREAD", "Total": "KXWNBATOTAL"},
    # Soccer: "Draw" lives INSIDE the moneyline book as the "Tie" outcome, so it
    # maps to the same series rather than one of its own.
    "MLS":  {"Moneyline": "KXMLSGAME",  "Spread": "KXMLSSPREAD",
             "Total": "KXMLSTOTAL", "Draw": "KXMLSGAME"},
    # WC deliberately absent: the World Cup is out of season, so the series
    # ticker cannot be verified against a live book right now — and guessing one
    # would silently resolve nothing while LOOKING wired, which is the failure
    # mode this whole exercise exists to remove. Add it (plus a country map)
    # when matches are listed again.
    "LIGAMX": {"Moneyline": "KXLIGAMXGAME", "Spread": "KXLIGAMXSPREAD",
               "Total": "KXLIGAMXTOTAL", "Draw": "KXLIGAMXGAME"},
    # CFB resolves team tokens structurally (no static map) — see kalshi.py.
    "CFB":  {"Moneyline": "KXNCAAFGAME", "Spread": "KXNCAAFSPREAD",
             "Total": "KXNCAAFTOTAL"},
    # IPL deliberately absent: Kalshi lists no per-match IPL markets.
}

MAX_ATTEMPTS = 3

# Bump this whenever the resolver or the price reader changes in a way that
# could rescue an entry it previously gave up on. Rows that exhausted
# MAX_ATTEMPTS under an OLDER version get exactly one more pass; rows that
# failed under the CURRENT version stay given up on, so a genuinely
# unmeasurable line is not retried forever.
#
# Without this, every resolver fix needed a hand-run backfill to take effect on
# the rows it was written for — and the rows most in need of rescue are exactly
# the ones already past MAX_ATTEMPTS. 119 rows were stranded that way when the
# CFB placeholder-date fix landed (Oct 31 2026).
RESOLVER_VERSION = 2
# Averaging window (seconds) at each CLV endpoint — see prices_at().
WINDOW_SECONDS = 900


def _f(x) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _parse_iso(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def fetch_markets(series: str, status: str, max_pages: int = 60) -> List[Dict]:
    """Markets for a series at a given status ('open' or 'settled').

    max_pages must be generous: TOTAL and SPREAD series list a LADDER of
    strikes (~8 markets per game, ~120/day), so 200-row pages run out after
    about three weeks of history. At 12 pages the backfill silently returned
    "0 markets" for older dates and marked 385 resolvable MLB rows unmatched.
    """
    out: List[Dict] = []
    cursor = None
    for _ in range(max_pages):
        params = {"series_ticker": series, "status": status, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        d = _get("/markets", params)
        if not d:
            break
        out.extend(d.get("markets", []))
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


def _anchor_series(sports: set) -> set:
    """Moneyline series for each sport — the join key for the other books."""
    out = set()
    for sp in sports:
        m = SPORT_SERIES.get(sp) or {}
        for k in ("Moneyline", "F5 Moneyline"):
            if m.get(k):
                out.add(m[k])
    return out


# ── Placeholder-dated series ────────────────────────────────────────────────
# Kalshi's college-football tickers carry a date that is NOT kickoff, and the
# exchange sometimes lists the same game twice: a voided market whose segment
# matches our stored date, and the real one filed a day earlier. Measured Oct
# 31 2026 on Pittsburgh @ Boston College (our date 2026-10-17):
#
#   KXNCAAFGAME-26OCT17PITTBC   closed 2026-10-06, result "scalar"  <- voided
#   KXNCAAFGAME-26OCT16PITTBC   closed 2026-10-17, result yes/no    <- real
#
# resolve_pick() joins on an EXACT event_date, so it matched the voided ticker,
# found no candles, burned all three attempts and gave up permanently. Half of
# CFB moneyline CLV went dark that way (coverage 47.5%) — on Saturdays only,
# which is every CFB slate that matters.
#
# kalshi_pricing.py already knows CFB cannot date its own games (_ESPN_ANCHORED
# + a ±2-day team join). This module never learned it — the fourth instance of
# a fix landing on N-1 of N call sites.
try:
    from src.data.kalshi_pricing import _ESPN_ANCHORED as _PLACEHOLDER_DATED
except Exception:            # pragma: no cover - import-safety only
    _PLACEHOLDER_DATED = {"CFB"}

# How far either side of our stored date to look. Matches the pricing path.
PLACEHOLDER_DATE_WINDOW = 2


def _exhausted(e: Dict) -> bool:
    """Has this entry run out of retries under the CURRENT resolver?

    An entry that burned its attempts under an older resolver gets one more
    pass — see RESOLVER_VERSION.
    """
    try:
        if (e.get("kalshi_clv_attempts") or 0) < MAX_ATTEMPTS:
            return False
        return int(e.get("kalshi_resolver_version") or 1) >= RESOLVER_VERSION
    except Exception:
        return True


def _candidate_dates(sport: str, game_date: str) -> List[str]:
    """Dates to try for one entry, nearest first.

    Exactly [game_date] for every sport that dates its own games — so nothing
    changes for them. Our own date always goes first, so a correct match is
    never displaced by a neighbour.
    """
    if (sport or "").upper() not in _PLACEHOLDER_DATED:
        return [game_date]
    try:
        d0 = datetime.strptime(game_date, "%Y-%m-%d").date()
    except Exception:
        return [game_date]
    out = [game_date]
    for off in range(1, PLACEHOLDER_DATE_WINDOW + 1):
        for delta in (-off, off):
            out.append((d0 + timedelta(days=delta)).isoformat())
    return out


def _is_voided(m: Dict) -> bool:
    """True for a settled market that never resolved to a real outcome.

    A finalized market whose result is neither "yes" nor "no" was voided or
    rescheduled: it has no closing price to read, and keeping it in the pool
    lets it shadow the real market for the same game.
    """
    try:
        status = str(m.get("status") or "").lower()
        if status not in ("settled", "finalized", "closed"):
            return False          # open books have no result yet
        res = str(m.get("result") or "").lower()
        return res not in ("yes", "no")
    except Exception:
        return False


def build_index(series_list: List[str], dates: set,
                max_pages: int = 60) -> Dict[str, List[Dict]]:
    """Open + settled markets for each series, filtered to the dates we need.

    Past games live under 'settled', current ones under 'open', and a backfill
    spans both — so we always union them.
    """
    idx: Dict[str, List[Dict]] = {}
    for s in series_list:
        markets = (fetch_markets(s, "open", max_pages) +
                   fetch_markets(s, "settled", max_pages))
        # Drop voided/rescheduled markets before the date filter — one of them
        # was shadowing the real CFB market for the same game (see _is_voided).
        markets = [m for m in markets if not _is_voided(m)]
        idx[s] = [m for m in markets if event_date(m) in dates]
        oldest = min((event_date(m) for m in idx[s] if event_date(m)), default=None)
        logger.info(f"Kalshi index {s}: {len(idx[s])} markets across {len(dates)} "
                    f"date(s), oldest {oldest}")
        if idx[s] and dates and oldest and oldest > min(dates):
            logger.warning(f"Kalshi index {s}: history starts {oldest} but "
                           f"oldest requested date is {min(dates)} — earlier "
                           f"entries cannot be backfilled from this series")
    return idx


def _mid_from_candle(candle: Dict, side: str) -> Optional[float]:
    """Mid price from a candle's closing bid/ask. Mirrors for the NO side."""
    yb = _f((candle.get("yes_bid") or {}).get("close_dollars"))
    ya = _f((candle.get("yes_ask") or {}).get("close_dollars"))
    if yb is None or ya is None or yb <= 0 or ya <= 0:
        # Fall back to traded price when the book is not quoted in that candle.
        p = _f((candle.get("price") or {}).get("close_dollars"))
        if p is None or p <= 0:
            return None
        yb = ya = p
    mid = (yb + ya) / 2.0
    if side == "no":
        mid = 1.0 - mid
    if not (0.0 < mid < 1.0):
        return None
    return round(mid, 4)


def prices_at(series: str, ticker: str, side: str,
              pick_dt: datetime, close_dt: datetime) -> Tuple[Optional[float], Optional[float]]:
    """(mid at pick time, mid at close). Both ends from Kalshi — never mix
    venues across the two ends of a CLV measurement."""
    start = int(pick_dt.timestamp()) - 3600
    end = int(close_dt.timestamp())
    if end <= start:
        return None, None
    # 1-MINUTE candles. Hourly is far too coarse: picks are locked ~1-8h before
    # first pitch, so an hourly series can hold a single candle and CLV comes
    # out an artificial 0.0000. (Kalshi supports 1, 60 and 1440 only — 5 is a
    # 400.) Falls back to hourly if the fine series is unavailable.
    candles = fetch_candles(series, ticker, start, end, period_interval=1)
    if not candles:
        candles = fetch_candles(series, ticker, start, end, period_interval=60)
    if not candles:
        return None, None

    pick_ts = int(pick_dt.timestamp())
    # AVERAGE A WINDOW OF MIDS, don't sample a single candle.
    #
    # Kalshi trades in 1-cent ticks, so a single mid can only ever land on a
    # half-cent and CLV comes out quantised to 0.5pp — LARGER than the ~0.4pp
    # effect we are trying to measure. (Measured Aug 27 2026: 2022 of 2022
    # kalshi_clv values were exact tick multiples, versus 78% continuous from
    # the sportsbook feed.) Averaging the mids over a short window around each
    # endpoint recovers sub-tick resolution and damps single-print noise, the
    # same way a closing line is normally taken over a window rather than an
    # instant.
    # Which candle timestamps fed each end. A thin book can fall back to the
    # SAME single candle at both ends, and the difference then comes out an
    # artificial 0.0000 that is indistinguishable from a market that genuinely
    # did not move. Tracked so the caller can reject that case.
    used: Dict[str, set] = {"pick": set(), "close": set()}

    def _window_mean(centre_ts: int, before: int, after: int,
                     tag: str = "") -> Optional[float]:
        vals = []
        for c in candles:
            ts = c.get("end_period_ts")
            if ts is None or not (centre_ts - before <= ts <= centre_ts + after):
                continue
            m = _mid_from_candle(c, side)
            if m is not None:
                vals.append(m)
                if tag:
                    used[tag].add(ts)
        return round(sum(vals) / len(vals), 5) if vals else None

    # At pick: look forward, the pick is taken at that moment.
    at_pick = _window_mean(pick_ts, 0, WINDOW_SECONDS, "pick")
    # At close: look back from first pitch — there is no "after".
    at_close = _window_mean(end, WINDOW_SECONDS, 0, "close")

    # Fall back to single candles when a window is empty (thin markets).
    if at_pick is None:
        for c in candles:
            m = _mid_from_candle(c, side)
            if m is not None and (c.get("end_period_ts") or 0) >= pick_ts:
                at_pick = m
                used["pick"] = {c.get("end_period_ts")}
                break
    if at_pick is None:
        for c in candles:
            m = _mid_from_candle(c, side)
            if m is not None:
                at_pick = m
                used["pick"] = {c.get("end_period_ts")}
                break
    if at_close is None:
        last = [(c.get("end_period_ts"), m) for c in candles
                if (c.get("end_period_ts") or 0) <= end
                and (m := _mid_from_candle(c, side)) is not None]
        if last:
            at_close = last[-1][1]
            used["close"] = {last[-1][0]}

    # Reject a pair that read the SAME candle at both ends: that is one price
    # reported twice, not a measurement of how the price moved. Letting it
    # through stamps a confident 0.0000 and dilutes the CLV signal with rows
    # that measured nothing — which is worse than a visible coverage gap,
    # because the gap at least shows up in the health report.
    if (at_pick is not None and at_close is not None
            and used["pick"] and used["pick"] == used["close"]
            and len(used["pick"]) == 1):
        return None, None
    return at_pick, at_close


def _teams_mappable(game: str, sport: str = "") -> bool:
    """Both teams must map to Kalshi tokens or the market can never resolve.

    Checked up front so unmapped sports are skipped cleanly rather than
    counted as failures — otherwise WNBA/MLS rows accumulate retry attempts
    against a feature that simply is not built yet, and would stay poisoned
    (attempts >= MAX_ATTEMPTS) even after a team map is added.
    """
    from src.data.kalshi import _team_token
    if " @ " not in (game or ""):
        return False
    # CFB tokens are derived from the live market list, not a static map, so
    # mappability can only be judged at resolve time.
    if (sport or "").upper() == "CFB":
        return True
    away, home = game.split(" @ ", 1)
    return bool(_team_token(away.strip()) and _team_token(home.strip()))


def _entry_to_pick(e: Dict) -> Dict[str, Any]:
    """Shadow-log entry -> the shape resolve_pick() expects."""
    game = e.get("game", "") or ""
    away, home = ("", "")
    if " @ " in game:
        away, home = game.split(" @ ", 1)
    # `pick` always carries the line ("Over 6.5", "Chicago White Sox +1.5");
    # `pick_side` sometimes strips it to a bare side ("over", team name), which
    # leaves the resolver unable to pick a strike off Kalshi's ladder.
    return {"bet_type": e.get("market_type"), "pick": e.get("pick") or e.get("pick_side"),
            "home_team": home.strip(), "away_team": away.strip()}


def _resolve_and_price(e: Dict, pick: Optional[Dict], idx: Dict[str, List[Dict]]
                       ) -> Tuple[Optional[Dict], Optional[float], Optional[float], str]:
    """Resolve one entry to a Kalshi market and read both ends of its CLV.

    Returns (resolved, at_pick, at_close, failure_reason). failure_reason is
    "" on success, else "unmatched" or "no_candles".

    ⚠️ ONE helper for both the shadow-log and decision-log passes on purpose.
    They carried identical copies of this logic, so the placeholder-date fix
    would have landed on one of them — which is the exact bug shape that put
    CFB moneyline CLV at 47.5% in the first place.

    Walks _candidate_dates() nearest-first and accepts the first date that both
    resolves AND yields candles: a voided CFB market resolves cleanly and then
    returns no prices, so resolution alone is not evidence of the right ticker.
    """
    if not pick:
        return None, None, None, "unmatched"
    sport = (e.get("sport") or "").upper()
    series_map = SPORT_SERIES.get(sport)
    pick_dt = _parse_iso(e.get("first_seen_at") or "") or (
        _parse_iso(e.get("commence_time", "")) - timedelta(hours=8))
    close_dt = _parse_iso(e.get("commence_time", ""))
    matched_any = False
    for d in _candidate_dates(sport, e.get("date", "")):
        r = resolve_pick(pick, idx, d, require_quote=False, series_map=series_map)
        if not r:
            continue
        matched_any = True
        at_pick, at_close = prices_at(r["series"], r["ticker"], r["side"],
                                      pick_dt, close_dt)
        if at_pick is not None and at_close is not None:
            if d != e.get("date", ""):
                logger.info(f"Kalshi CLV: {e.get('game','')} matched under "
                            f"{d}, not our {e.get('date','')} — placeholder "
                            f"ticker date")
            return r, at_pick, at_close, ""
    return None, None, None, ("no_candles" if matched_any else "unmatched")


def update_shadow_log_kalshi_clv(since: str = "0000-00-00",
                                 max_entries: int = 1500,
                                 sports: Optional[List[str]] = None,
                                 recompute: bool = False) -> Dict[str, int]:
    """Stamp kalshi_prob_at_pick / kalshi_prob_at_close / kalshi_clv.

    Additive only — existing clv / market_prob_at_close are never touched.
    Idempotent: entries that already carry kalshi_clv are skipped, so this is
    safe to run repeatedly and safe to interrupt.
    """
    summary = {"stamped": 0, "unmatched": 0, "no_candles": 0, "skipped": 0,
               "unmapped": 0}
    if not enabled():
        return summary
    try:
        from src.state.shadow_log import SHADOW_LOG_DIR, _load_shard, _save_shard_atomic

        now = datetime.now(timezone.utc)
        shards = {}
        todo: List[Tuple[Any, Dict]] = []
        for path in sorted(SHADOW_LOG_DIR.glob("*.json")):
            shard = _load_shard(path)
            shards[path] = shard
            for e in shard.get("entries", {}).values():
                if e.get("kalshi_clv") is not None and not recompute:
                    continue
                if _exhausted(e) and not recompute:
                    continue
                if (e.get("date") or "") < since:
                    continue
                sport = (e.get("sport") or "").upper()
                if sports and sport not in sports:
                    continue
                mt = e.get("market_type")
                if sport not in SPORT_SERIES or mt not in SPORT_SERIES[sport]:
                    continue
                if not _teams_mappable(e.get("game", ""), sport):
                    summary["unmapped"] += 1
                    continue
                ct = _parse_iso(e.get("commence_time", ""))
                if ct is None or ct > now:
                    summary["skipped"] += 1
                    continue
                todo.append((path, e))
        if not todo:
            return summary
        todo = todo[:max_entries]

        dates = {d for _, e in todo
                 for d in _candidate_dates((e.get("sport") or "").upper(),
                                           e.get("date") or "") if d}
        series_needed = sorted({SPORT_SERIES[(e.get("sport") or "").upper()][e["market_type"]]
                                for _, e in todo})
        # ±0.5 F5 spreads resolve against the F5 winner book.
        if any(e["market_type"] == "F5 Spread" for _, e in todo):
            series_needed = sorted(set(series_needed) | {"KXMLBF5"})
        # The moneyline book of every sport in play is the ticker ANCHOR that
        # spread/total resolution joins on, so it must be indexed even when we
        # have no moneyline pick of our own that day.
        series_needed = sorted(set(series_needed) | _anchor_series(
            {(e.get("sport") or "").upper() for _, e in todo}))
        logger.info(f"Kalshi CLV: {len(todo)} entries, {len(dates)} date(s), "
                    f"series {series_needed}")
        idx = build_index(series_needed, dates)

        modified = set()
        for path, e in todo:
            r, at_pick, at_close, why = _resolve_and_price(
                e, _entry_to_pick(e), idx)
            if why:
                e["kalshi_clv_attempts"] = (e.get("kalshi_clv_attempts") or 0) + 1
                e["kalshi_resolver_version"] = RESOLVER_VERSION
                summary[why] += 1
                modified.add(path)
                continue
            e["kalshi_ticker"] = r["ticker"]
            e["kalshi_side"] = r["side"]
            e["kalshi_prob_at_pick"] = at_pick
            e["kalshi_prob_at_close"] = at_close
            e["kalshi_clv"] = round(at_close - at_pick, 4)
            e["kalshi_clv_captured_at"] = now.isoformat()
            summary["stamped"] += 1
            modified.add(path)

            # Checkpoint periodically. A full backfill is hundreds of throttled
            # requests and can run for many minutes; writing only at the end
            # meant an interrupt threw away every stamp. Writes are atomic and
            # the pass is idempotent, so a partial flush is always safe.
            done = summary["stamped"] + summary["unmatched"] + summary["no_candles"]
            if done % 50 == 0:
                for _p in list(modified):
                    _save_shard_atomic(_p, shards[_p])
                logger.info(f"Kalshi CLV: checkpoint at {done} processed "
                            f"({summary['stamped']} stamped)")

        for path in modified:
            _save_shard_atomic(path, shards[path])
        logger.info(f"Kalshi CLV: {summary}")
        return summary
    except Exception as ex:
        logger.error(f"Kalshi CLV update failed (non-fatal): {ex}")
        return summary

def _decision_entry_to_pick(e: Dict) -> Optional[Dict[str, Any]]:
    """Decision-log entry -> the shape resolve_pick() expects.

    The decision log stores `side` and `line` SEPARATELY, unlike the shadow log
    whose `pick` already carries the line. Reconstruct the pick text so the
    resolver can choose the right rung off Kalshi's strike ladder.
    """
    game = e.get("game", "") or ""
    if " @ " not in game:
        return None
    away, home = [x.strip() for x in game.split(" @ ", 1)]
    mt = e.get("market_type") or ""
    side = str(e.get("side") or "")
    line = e.get("line")

    if mt in ("Moneyline", "F5 Moneyline"):
        pick = side
    elif mt in ("Spread", "F5 Spread"):
        if line is None:
            return None
        pick = f"{side} {float(line):+.1f}"
    elif mt in ("Total", "F5 Total"):
        if line is None:
            return None
        pick = f"{'Over' if side.lower().startswith('o') else 'Under'} {float(line)}"
    elif mt == "Draw":
        # Soccer draws ARE priced on Kalshi, as the "Tie" outcome inside the
        # moneyline book. This branch did not exist, so every Draw candidate
        # fell through to None and was never even attempted — 58 MLS and 24
        # LigaMX rows in September alone.
        pick = "Draw"
    else:
        return None          # F5 Tie has no reliable draw price — skip
    return {"bet_type": mt, "pick": pick, "home_team": home, "away_team": away}


def update_decision_log_kalshi_clv(since: str = "0000-00-00",
                                   max_entries: int = 2000,
                                   recompute: bool = False) -> Dict[str, int]:
    """Stamp kalshi_clv onto DECISION-LOG candidates — including rejected sides.

    This is the half that makes the archive worth keeping: CLV on picks the
    model REJECTED, which is how we test whether our selection adds anything.
    It used to ride along with the Odds API pass; that feed is off, so without
    this the candidate archive silently stops accruing CLV (183 of 719 rows in
    the week the switch landed).

    Additive and idempotent, exactly like the shadow-log pass.
    """
    summary = {"stamped": 0, "unmatched": 0, "no_candles": 0, "skipped": 0,
               "unmapped": 0}
    if not enabled():
        return summary
    try:
        from src.state import decision_log as _dl

        now = datetime.now(timezone.utc)
        shards, todo = {}, []
        for path in sorted(_dl.DECISION_LOG_DIR.glob("*.json")):
            shard = _dl._load_shard(path)
            shards[path] = shard
            for e in shard.get("entries", {}).values():
                if e.get("kalshi_clv") is not None and not recompute:
                    continue
                if _exhausted(e) and not recompute:
                    continue
                if (e.get("date") or "") < since:
                    continue
                sport = (e.get("sport") or "").upper()
                mt = e.get("market_type")
                if sport not in SPORT_SERIES or mt not in SPORT_SERIES[sport]:
                    continue
                if not _teams_mappable(e.get("game", ""), sport):
                    summary["unmapped"] += 1
                    continue
                ct = _parse_iso(e.get("commence_time", ""))
                if ct is None or ct > now:
                    summary["skipped"] += 1
                    continue
                todo.append((path, e))
        if not todo:
            return summary
        todo = todo[:max_entries]

        dates = {d for _, e in todo
                 for d in _candidate_dates((e.get("sport") or "").upper(),
                                           e.get("date") or "") if d}
        series = sorted({SPORT_SERIES[(e.get("sport") or "").upper()][e["market_type"]]
                         for _, e in todo})
        if any(e["market_type"] == "F5 Spread" for _, e in todo):
            series = sorted(set(series) | {"KXMLBF5"})
        series = sorted(set(series) | _anchor_series(
            {(e.get("sport") or "").upper() for _, e in todo}))
        logger.info(f"Kalshi decision CLV: {len(todo)} candidates, {len(dates)} date(s)")
        idx = build_index(series, dates)

        modified = set()
        for i, (path, e) in enumerate(todo, 1):
            r, at_pick, at_close, why = _resolve_and_price(
                e, _decision_entry_to_pick(e), idx)
            if why:
                e["kalshi_clv_attempts"] = (e.get("kalshi_clv_attempts") or 0) + 1
                e["kalshi_resolver_version"] = RESOLVER_VERSION
                summary[why] += 1
                modified.add(path)
                continue
            e["kalshi_ticker"] = r["ticker"]
            e["kalshi_prob_at_pick"] = at_pick
            e["kalshi_prob_at_close"] = at_close
            e["kalshi_clv"] = round(at_close - at_pick, 5)
            e["kalshi_clv_captured_at"] = now.isoformat()
            summary["stamped"] += 1
            modified.add(path)
            if i % 50 == 0:
                for _p in list(modified):
                    _dl._save_shard_atomic(_p, shards[_p])

        for path in modified:
            _dl._save_shard_atomic(path, shards[path])
        logger.info(f"Kalshi decision CLV: {summary}")
        return summary
    except Exception as ex:
        logger.error(f"Kalshi decision CLV failed (non-fatal): {ex}")
        return summary


# ── Props (Dec 2 2026) ────────────────────────────────────────────────────────
#: Rows per night are ~1,000 but they share ~800 tickers (Yes and No of one
#: rung read the same book), and one candle fetch serves both sides. The cap
#: bounds a pathological night; the card's own props are always done first.
PROP_CLV_MAX_TICKERS = 1500
PROP_CLV_MAX_ATTEMPTS = 3


def _event_markets(series: str, code: str) -> List[Dict]:
    """Every market of `series` whose event ticker carries date `code`,
    whatever its status (inactive included)."""
    out: List[Dict] = []
    d = _get("/events", {"series_ticker": series, "limit": 200})
    for ev in (d or {}).get("events", []) or []:
        et = ev.get("event_ticker", "")
        if code in et:
            m = _get("/markets", {"event_ticker": et, "limit": 1000})
            out.extend((m or {}).get("markets", []) or [])
    return out


_PROP_TICKER_INDEX: Dict[Tuple[str, str], Dict[Tuple[str, str, float], str]] = {}


def _prop_ticker_index(sport: str, slate_date: str) -> Dict[Tuple[str, str, float], str]:
    """{(prop_type, player name_key, rung): ticker} for one sport-date, built
    from Kalshi's market list. Fallback for prop-log rows written before the
    ticker was stored (Dec 2 2026) — rows now carry `kalshi_ticker` directly.
    The date code (26DEC02) is matched on the EVENT ticker, so a player's
    other games never collide."""
    key = (sport.upper(), slate_date)
    if key in _PROP_TICKER_INDEX:
        return _PROP_TICKER_INDEX[key]
    out: Dict[Tuple[str, str, float], str] = {}
    try:
        from src.data.kalshi_props import PROP_SERIES, _parse_subtitle, BINARY_RUNGS
        from src.data.player_names import name_key
        d = datetime.fromisoformat(slate_date)
        code = d.strftime("%y%b%d").upper()          # 26DEC02
        for label, spec in (PROP_SERIES.get(sport.upper()) or {}).items():
            series = spec[0] if isinstance(spec, (tuple, list)) else spec
            for status in ("open", "closed", "settled", None):
                # status None = no filter: also returns INACTIVE markets (a
                # late-scratched player's rungs, e.g. Towns Dec 2 2026).
                for m in (fetch_markets(series, status, max_pages=10) if status
                          else _event_markets(series, code)):
                    if code not in str(m.get("event_ticker", "")):
                        continue
                    parsed = _parse_subtitle(m.get("yes_sub_title"))
                    if not parsed and series in BINARY_RUNGS:     # double-double: name only
                        _nm = str(m.get("yes_sub_title") or "").strip()
                        parsed = (_nm, BINARY_RUNGS[series]) if _nm else None
                    if not parsed:
                        continue
                    player, thresh = parsed
                    out.setdefault((label, name_key(player), float(thresh)), m.get("ticker"))
    except Exception as e:
        logger.warning(f"prop ticker index {sport} {slate_date} failed: {e}")
    _PROP_TICKER_INDEX[key] = out
    return out


def update_prop_log_kalshi_clv(since: str, until: Optional[str] = None,
                               max_tickers: int = PROP_CLV_MAX_TICKERS) -> Dict[str, int]:
    """Kalshi CLV for every prop candidate in state/prop_log/ (made AND rejected).

    Same measurement as the game bets: Kalshi mid when we first saw the rung
    (`first_seen_at`) vs the 15-minute mean mid before the game started
    (`commence_time`), both ends from Kalshi 1-minute candles (prices_at).
    Positive = the price moved toward our side after we flagged it.

    Writes kalshi_prob_at_pick / kalshi_prob_at_close / kalshi_clv (probability
    units, like the shadow log) and counts attempts, giving up after 3 so a
    dead ticker is not re-fetched every night. Display-and-analysis only —
    prop CLV never feeds the CLV governor (props carry no money). Never raises.
    """
    from src.state import prop_log as _pl
    stats = {"rows": 0, "tickers": 0, "stamped": 0, "no_data": 0, "skipped_not_started": 0}
    try:
        files = sorted(_pl.PROP_LOG_DIR.glob("*.json"))
    except Exception:
        return stats
    now = datetime.now(timezone.utc)
    for path in files:
        d = path.stem
        if d < since or (until and d > until):
            continue
        try:
            data = _pl._load(path)
        except Exception as e:
            logger.warning(f"prop CLV: {path} unreadable: {e}")
            continue
        todo: Dict[str, List[Dict]] = {}
        for e in data.get("entries", {}).values():
            if e.get("kalshi_clv") is not None:
                continue
            if not e.get("kalshi_ticker"):
                try:
                    from src.data.player_names import name_key
                    idx = _prop_ticker_index(str(e.get("sport", "")), d)
                    e["kalshi_ticker"] = idx.get((e.get("prop_type"), name_key(e.get("player")),
                                                  float(e.get("rung"))))
                except Exception:
                    pass
                if not e.get("kalshi_ticker"):
                    continue
            if int(e.get("clv_attempts") or 0) >= PROP_CLV_MAX_ATTEMPTS:
                continue
            ct = _parse_iso(e.get("commence_time") or "")
            if ct is None or ct > now:
                stats["skipped_not_started"] += 1
                continue
            todo.setdefault(e["kalshi_ticker"], []).append(e)
        if not todo:
            continue
        # Card props first, so a capped night still measures what was shown.
        order = sorted(todo, key=lambda t: not any(r.get("shown") for r in todo[t]))
        changed = False
        for ticker in order:
            if stats["tickers"] >= max_tickers:
                break
            rows = todo[ticker]
            stats["tickers"] += 1
            stats["rows"] += len(rows)
            first = min((r.get("first_seen_at") or "" for r in rows), default="")
            pick_dt = _parse_iso(first)
            close_dt = _parse_iso(rows[0].get("commence_time") or "")
            series = ticker.split("-")[0]
            yes_pick = yes_close = None
            if pick_dt and close_dt:
                try:
                    yes_pick, yes_close = prices_at(series, ticker, "yes", pick_dt, close_dt)
                except Exception as ex:
                    logger.debug(f"prop CLV {ticker}: {ex}")
            for r in rows:
                r["clv_attempts"] = int(r.get("clv_attempts") or 0) + 1
                changed = True
                if yes_pick is None or yes_close is None:
                    stats["no_data"] += 1
                    continue
                if str(r.get("side", "")).lower() == "no":
                    at_pick, at_close = 1.0 - yes_pick, 1.0 - yes_close
                else:
                    at_pick, at_close = yes_pick, yes_close
                r["kalshi_prob_at_pick"] = round(at_pick, 5)
                r["kalshi_prob_at_close"] = round(at_close, 5)
                r["kalshi_clv"] = round(at_close - at_pick, 5)
                stats["stamped"] += 1
        if changed:
            try:
                _pl._save(path, data)
            except Exception as e:
                logger.warning(f"prop CLV: save {path} failed: {e}")
    return stats
