"""
Entry point. Can be run directly or via GitHub Actions.

Usage:
  python -m src.main                  # full run (NBA + MLB)
  python -m src.main --league nba     # NBA only
  python -m src.main --league mlb     # MLB only
  python -m src.main --no-email       # skip email delivery
"""
import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader

from src.config import (
    ODDS_API_KEY, REPORT_DIR, REPORT_FILE,
    MAX_SINGLE_BETS, MAX_BUDGET_BETS_PER_GAME, MAX_PROPS_PER_SPORT, MIN_EDGE, BUDGET_MIN_EDGE,
    PWA_HIDDEN_MARKETS, PWA_MODEL_PROB_FLOOR, BUDGET_EXCLUDED_MARKETS,
    MAX_DAILY_EXPOSURE_PCT,
)
from src.data.odds_client import get_last_api_error, get_api_credits
from src.models.parlay_builder import build_parlays
# Sport modules — each encapsulates fetch / context / analyze / props for its sport
from src.sports.nba      import nba
from src.sports.mlb      import mlb
from src.sports.nfl      import nfl
from src.sports.nhl      import nhl
from src.sports.ipl      import ipl
from src.sports.wnba     import wnba
from src.sports.mls      import mls
from src.sports.wc       import wc
from src.sports.ligamx   import ligamx
from src.sports.cfb      import cfb
from src.sports.registry import REGISTRY

# Maps every registry slug to its module singleton — used by the analysis loop.
# Add a new entry here when a new sport module is created.
SPORT_MODULES: dict = {
    "nba": nba, "mlb": mlb, "nfl": nfl, "nhl": nhl,
    "ipl": ipl, "wnba": wnba, "mls": mls, "wc": wc, "ligamx": ligamx,
    "cfb": cfb,
}
from src.state.manager import (
    load_state, save_state, merge_picks,
    bet_to_dict, parlay_to_dict, prop_to_dict,
    _game_started, _update_lock_flags,
)
from src.report.card_context import build_card_context, build_prop_context
from src.data.outcome_checker import (
    check_and_settle, check_and_settle_props,
    check_and_settle_watchlist,      # NHL date-based settlement
    settle_watchlist_pending,        # IPL (+ future leagues) rolling pending settlement
    load_watchlist_pending, save_watchlist_pending,
    load_watchlist_today_settled,
)
from src.report.generator import build_report
from src.report.email_sender import send_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("main")


def _slot_sort_key(rec):
    """
    Canonical sort key for slot-filling decisions across budget singles, props,
    display singles, and own-tile sports.

    Confidence-first: HIGH-confidence picks always rank above MEDIUM regardless
    of edge magnitude. Within each confidence tier, higher *effective* edge
    wins — where effective_edge = raw_edge × calibration_ratio.

    During Phase 0 (no calibration data yet), calibration_ratio is 1.0 for
    every sport × market, so this behaves identically to ranking by raw edge.
    As shadow log data accumulates and sports auto-promote to Phase A/B, the
    same chokepoint progressively factors in realised hit rates without any
    other code changes.
    """
    eff = _effective_edge_safe(rec)
    # When the credibility cap fires, multiple picks share the same capped edge.
    # Break ties using the raw (pre-cap) model probability so higher-conviction
    # picks rank first even when their display edge is identical.
    raw_prob = getattr(rec, "model_prob_raw", None) or getattr(rec, "model_prob", 0.5)
    return (0 if rec.confidence == "HIGH" else 1, -eff, -raw_prob)


# HIGH-confidence edge threshold — mirrors _confidence_label / _mlb_conf in
# edge_finder. Used by _recalibrate_confidence to downgrade picks whose edge,
# once shrunk by the calibration ratio, no longer clears the HIGH bar.
_HIGH_CONF_EDGE = 0.07


def _effective_edge_safe(rec) -> float:
    """
    Calibration-adjusted edge with a safe fallback to raw edge.

    effective_edge = raw_edge × calibration_ratio(sport, market, model_prob).
    In Phase 0 the ratio is 1.0, so this equals the raw edge and behaviour is
    unchanged. Any failure (missing state, import error) falls back to raw edge
    so selection never blocks on the calibration layer.
    """
    try:
        from src.state.calibration import effective_edge
        return float(effective_edge(rec))
    except Exception:
        return float(getattr(rec, "edge", 0.0) or 0.0)


def _clv_gate_safe(rec) -> bool:
    """
    CLV governor gate with a safe fail-open default.

    Blocks a pick from the BUDGET pool only when its (sport, market_type) has
    an earned negative closing-line-value record (see src/state/clv_governor).
    Phase 0 (n < 30 graded picks) gates nothing, so behaviour is identical to
    pre-deployment until CLV data accumulates. Any failure returns True so the
    governor can never empty the card by accident.
    """
    try:
        from src.state.clv_governor import clv_gate
        allowed, reason = clv_gate(rec)
        if not allowed:
            logger.info(
                f"Budget gate: {getattr(rec, 'sport', '?')} {getattr(rec, 'pick', '?')} "
                f"excluded — {reason}"
            )
        return allowed
    except Exception:
        return True


def _budget_block_reason(rec) -> Optional[str]:
    """Why this pick cannot take real money, or None if it can.

    ONE definition of budget eligibility, used both to filter the pool and to
    explain the result on the card. The order is deliberate: the cheapest and
    most specific reason first, so the message a reader sees names the actual
    blocker rather than the first of several.

    These are the "refused" and "cannot" reasons — properties of the pick and
    its market. Losing a slot race to a better pick in the same game, or
    ranking outside the top five, is decided later against the whole slate and
    is explained by the report instead.
    """
    try:
        if rec.bet_type in BUDGET_EXCLUDED_MARKETS:
            return f"{rec.bet_type} is display-and-log only — not routed to money"
        if not _pwa_display_eligible(rec):
            return "below the display probability floor"
        eff = _effective_edge_safe(rec)
        if eff < BUDGET_MIN_EDGE:
            return (f"effective edge {eff * 100:.1f}% is under the "
                    f"{BUDGET_MIN_EDGE * 100:.0f}% real-money floor")
        from src.state.clv_governor import clv_gate
        allowed, reason = clv_gate(rec)
        if not allowed:
            return reason or "gated by the CLV governor"
        from src.state.outcome_governor import outcome_gate
        allowed, reason = outcome_gate(rec)
        if not allowed:
            return reason or "gated by the outcome governor"
        if getattr(rec.sizing, "num_contracts", 0) <= 0:
            # Kelly asked for less than one contract and contracts are whole.
            # At a small bankroll this is common and is NOT a defect: on
            # 2026-10-30 "Florida Panthers -1.5" sized to $0.43 against a
            # $0.465 contract — 92% of a contract, truncated to zero.
            alloc = getattr(rec.sizing, "dollar_allocation", 0.0) or 0.0
            price = getattr(rec.sizing, "contract_price", 0.0) or 0.0
            if alloc and price:
                return (f"Kelly stake ${alloc:.2f} is less than one contract "
                        f"at ${price:.2f} — rounds to zero")
            return "stake rounds to zero contracts"
        return None
    except Exception:
        # Fail OPEN, matching every other gate here: an unexplainable pick is
        # allowed rather than silently dropped.
        return None


def _outcome_gate_safe(rec) -> bool:
    """
    Outcome governor gate with a safe fail-open default.

    The SECOND arm beside the CLV gate, and the two are combined with AND —
    either may block a pick, neither can un-block what the other stopped.
    That asymmetry is the point: CLV said NFL was fine (+0.14pp, the only
    positive budget sport) while NFL picks won 43.4% against a market implying
    50.7%. A single-signal governor is only as good as its blind spot.

    Phase 0 (fewer than 200 graded picks for the sport) gates nothing, so
    behaviour is unchanged until a market has earned a verdict. Any failure
    returns True.
    """
    try:
        from src.state.outcome_governor import outcome_gate
        allowed, reason = outcome_gate(rec)
        if not allowed:
            logger.info(
                f"Budget gate: {getattr(rec, 'sport', '?')} {getattr(rec, 'pick', '?')} "
                f"excluded — {reason}"
            )
        return allowed
    except Exception:
        return True


def _pwa_display_eligible(rec) -> bool:
    """
    DISPLAY/BUDGET gate for the PWA + today's card. Returns False to HIDE a pick
    from what the user sees and bets — NEVER from the shadow/decision logs, which
    keep recording every candidate for analysis.

    Hides: structurally-bad markets (PWA_HIDDEN_MARKETS — totals/draws, negative
    CLV everywhere) and deep-longshot picks the model rates below
    PWA_MODEL_PROB_FLOOR (the tail where the model is most overconfident, CLV is
    least reliable, and realized ROI is negative). Fail-open on any error.
    """
    try:
        if (getattr(rec, "bet_type", "") or "") in PWA_HIDDEN_MARKETS:
            return False
        mp = getattr(rec, "model_prob", None)
        if mp is not None and float(mp) < PWA_MODEL_PROB_FLOOR:
            return False
        return True
    except Exception:
        return True


def _resize_with_calibrated_probs(recs) -> None:
    """
    Re-run Kelly sizing on the CALIBRATED probability instead of the raw model
    probability.

    The calibration layer already shrinks edges for ranking (effective_edge),
    but Kelly was still sizing stakes off the raw probability — systematically
    over-staking the worst-calibrated markets. The calibrated probability is
    market_prob + effective_edge (i.e. the model's belief after the measured
    realised/predicted correction); Kelly runs on that.

    Phase 0 (ratio 1.0) leaves the calibrated prob equal to the raw prob, so
    sizing is byte-identical until a market has earned a correction. Watchlist
    recs (zero sizing by design) are skipped. Display fields (model_prob_pct
    on cards) keep showing the raw model probability — only stakes change.
    Failures leave the original sizing untouched.
    """
    from src.models.kelly import robinhood_kelly
    from src.state.bankroll import reconcile_bankroll_from_history
    _bankroll = reconcile_bankroll_from_history()
    for r in recs:
        try:
            sz = getattr(r, "sizing", None)
            if sz is None or (sz.num_contracts <= 0 and sz.dollar_allocation <= 0):
                continue   # watchlist sports use zero sizing by design
            eff = _effective_edge_safe(r)
            cal_prob = min(1.0, max(0.0, float(r.market_prob) + eff))
            r.model_prob_calibrated = round(cal_prob, 4)
            # Always resize with rolling bankroll — even Phase 0 (cal_prob == model_prob)
            # so stakes scale with the compounded bankroll, not the fixed DAILY_BUDGET.
            r.sizing = robinhood_kelly(cal_prob, float(r.market_prob), budget=_bankroll)
        except Exception:
            continue


def _rolling_bankroll() -> float:
    """The bankroll every sizing path must agree on, fail-open.

    Singles get it via _resize_with_calibrated_probs, parlays via
    build_parlays, and the exposure cap re-reads it. One helper so the three
    cannot drift: a parlay sized off a different bankroll than the cap
    measures against is exactly the class of bug fixed on Dec 1 2026.
    """
    try:
        from src.state.bankroll import reconcile_bankroll_from_history
        return float(reconcile_bankroll_from_history())
    except Exception:
        from src.config import DAILY_BUDGET
        logger.warning("Bankroll unavailable — falling back to DAILY_BUDGET for sizing")
        return float(DAILY_BUDGET)


def _cap_daily_exposure_safe(singles, parlays, label: str = "") -> dict:
    """Bound the TOTAL staked today to MAX_DAILY_EXPOSURE_PCT of the bankroll.

    ⚠️ WHY THIS EXISTS. Kelly is a per-bet rule: its fraction is a fraction of
    the bankroll only if you place one bet. `_resize_with_calibrated_probs`
    calls robinhood_kelly() once per pick with the FULL bankroll as the budget,
    and the card then sums ~5 singles + 2 parlays — so nothing bounded the DAY.
    `reserve` on the report is computed with max(0, ...) and is display-only, so
    it never restrained anything either. Measured over 207 betting days: median
    day staked 36% of bankroll, mean 58%, p90 163%, max 204%, and 39 days
    staked more than the whole bankroll.

    Singles come FIRST and in card order, so when capacity runs out it is the
    lowest-ranked single and then the parlays that lose contracts. Parlays are
    included because exposure is exposure. (Until Dec 1 2026 they were not even
    sized off the rolling bankroll — parlay_kelly defaulted to DAILY_BUDGET and
    build_parlays never passed a budget; both defaults are now gone.)

    Fail-open and idempotent, like every other governor here: any failure
    leaves sizing exactly as Kelly set it, and a card already under the cap is
    returned untouched.
    """
    try:
        from src.models.kelly import cap_total_exposure
        bankroll = _rolling_bankroll()
        rep = cap_total_exposure(list(singles or []) + list(parlays or []),
                                 bankroll, MAX_DAILY_EXPOSURE_PCT)
        tag = f" [{label}]" if label else ""
        if rep.get("capped"):
            logger.warning(
                f"Daily exposure cap{tag}: ${rep['before']:.2f} -> ${rep['after']:.2f} "
                f"(limit ${rep['limit']:.2f} = {MAX_DAILY_EXPOSURE_PCT:.0%} of "
                f"${rep['bankroll']:.2f} bankroll); {rep['zeroed']} bet(s) zeroed"
            )
            if rep.get("zeroed") and rep["zeroed"] >= rep.get("rows", 0):
                logger.warning(
                    "Daily exposure cap zeroed the ENTIRE card — the bankroll is "
                    "at or near the floor, so the cap allows less than one "
                    "contract. This is the cap working, not a pricing failure."
                )
        else:
            logger.info(
                f"Daily exposure{tag}: ${rep['before']:.2f} of ${rep['limit']:.2f} "
                f"allowed ({MAX_DAILY_EXPOSURE_PCT:.0%} of ${rep['bankroll']:.2f}) — under cap"
            )
        return rep
    except Exception as e:
        logger.warning(f"Daily exposure cap skipped (non-fatal): {e}")
        return {}


def _recalibrate_confidence(recs) -> None:
    """
    Downgrade HIGH → MEDIUM for any pick whose *calibrated* edge falls below the
    HIGH threshold. Confidence is assigned in edge_finder from the RAW edge, so
    a systematically overconfident market (e.g. game totals) can earn HIGH off
    an inflated raw edge and then jump the confidence-first slot queue ahead of
    better-calibrated Moneyline/Spread picks. Routing the label through the
    calibration ratio keeps confidence honest.

    Downgrade-only by design: never promotes MEDIUM → HIGH. In Phase 0 the ratio
    is 1.0 and effective edge == raw edge, so nothing is downgraded and behaviour
    is identical to before calibration data exists.
    """
    for r in recs:
        if getattr(r, "confidence", "") == "HIGH" and _effective_edge_safe(r) < _HIGH_CONF_EDGE:
            # Pattern-promoted picks (dog + better starter) earned HIGH from a
            # validated result pattern, not from edge magnitude — the edge-based
            # downgrade doesn't apply to them (Jul 4 2026).
            if getattr(r, "dog_better_starter", False):
                continue
            r.confidence = "MEDIUM"


# ---------------------------------------------------------------------------
# Narrative/context hydration helpers
# Recompute display fields for pick dicts saved before the card context feature
# was deployed (those dicts have signals/research but no narrative/context key).
# ---------------------------------------------------------------------------

def _hydrate_bet(d: dict) -> dict:
    # Re-compute if narrative key is missing OR empty (e.g. saved before a sport's
    # narrative was implemented — WNBA/IPL added May 2026).
    if d.get("narrative"):
        return d
    narrative, context = build_card_context(
        d.get("sport", ""), d.get("pick", ""), d.get("bet_type", ""),
        d.get("signals", []), d.get("research", []),
        d.get("model_prob_pct", 50) / 100,
        d.get("market_prob_pct", 50) / 100,
        d.get("edge_pct", 0) / 100,
    )
    return {**d, "narrative": narrative, "context": context}


def _hydrate_prop(d: dict) -> dict:
    from src.state.manager import _prop_stat_avg
    out = d
    if "narrative" not in d:
        narrative, context = build_prop_context(
            d.get("sport", ""), d.get("prop_type", ""), d.get("player", ""),
            d.get("team", ""), d.get("opponent", ""),
            d.get("signals", []), d.get("research", []),
            d.get("model_line", d.get("market_line", 0)),
            d.get("market_line", 0),
            d.get("edge_pct", 0) / 100,
        )
        out = {**out, "narrative": narrative, "context": context}
    if "prop_stat_avg" not in d:
        out = {**out, "prop_stat_avg": _prop_stat_avg(d.get("signals", []), d.get("prop_type", ""))}
    return out


def _write_sw(out_dir: Path, run_date) -> None:
    """Rewrite sw.js with a RUN-UNIQUE cache name so browsers detect a new SW.

    The key used to be the date alone, which has two failure modes:

    1. The report publishes several times a day (morning run, then subsequent
       refreshes). Every one of those reused the same key, so the activate
       handler — which deletes caches whose name != CACHE — never cleared the
       earlier copy, and the app could keep serving a stale page offline.
    2. Aug 26 2026: a bad build published key 'picks-2026-08-26' carrying an
       EMPTY report. Reverting the page left that key alive in browsers, and
       the next genuine run would have re-published the very same key —
       matching the poisoned cache and leaving it in place.

    A timestamp makes every publish distinct, so each one invalidates whatever
    came before it.
    """
    sw_path = out_dir / "sw.js"
    if not sw_path.exists():
        return
    try:
        content = sw_path.read_text(encoding="utf-8")
        import re as _re
        from datetime import datetime as _dt, timezone as _tz
        stamp = f"{run_date.isoformat()}-{_dt.now(_tz.utc).strftime('%H%M%S')}"
        new_content = _re.sub(
            r"const CACHE = 'picks-[^']*';",
            f"const CACHE = 'picks-{stamp}';",
            content,
        )
        if new_content != content:
            sw_path.write_text(new_content, encoding="utf-8")
            logger.info(f"sw.js updated: cache key → picks-{stamp}")
    except Exception as e:
        logger.warning(f"sw.js update skipped: {e}")


def run(leagues: list[str], send_email: bool = True, reevaluate: bool = False,
        code_only: bool = False) -> int:
    from src.data.odds_client import _today_pacific
    today     = _today_pacific()
    today_str = today.isoformat()   # string form used by sport module APIs
    errors: list[str] = []

    # ------------------------------------------------------------------ #
    #  Code-only mode: re-render from saved state, zero API calls
    # ------------------------------------------------------------------ #
    if code_only:
        state = load_state(today)
        if state is not None:
            logger.info("Code-only mode — re-rendering report from saved state (no API calls)")
            # Use the state file's own date so TODAY_DATE in the JS matches the picks'
            # game dates. Without this, ESPN scoreboard calls use today's date and
            # can't match picks from a prior day (e.g. morning hasn't run yet).
            state_date_str = state.get("date", "")
            if state_date_str:
                try:
                    from datetime import date as _date
                    today = _date.fromisoformat(state_date_str)
                except ValueError:
                    pass
            final_singles   = state.get("singles", [])
            final_parlays   = state.get("parlays", [])
            final_props     = state.get("props",   [])
            change_warnings = state.get("warnings", [])
            saved_credits   = state.get("odds_api_credits", {})
            final_singles_display = state.get("singles_display") or final_singles
            final_props_display   = state.get("props_display")   or final_props
            # Own-tile display picks — loaded per registered own-tile sport.
            _own_displays_loaded = {
                _s: state.get(f"{_s}_display", [])
                for _s in REGISTRY
                if not REGISTRY[_s].caps.in_main_display_pool
            }
            final_ipl_display  = _own_displays_loaded.get("ipl",  [])
            final_wnba_display = _own_displays_loaded.get("wnba", [])
            final_mls_display  = _own_displays_loaded.get("mls",  [])
            final_wc_display   = _own_displays_loaded.get("wc",   [])
            final_ligamx_display = _own_displays_loaded.get("ligamx", [])
            final_cfb_display  = _own_displays_loaded.get("cfb",  [])

            # Apply current lock flags — state was written before some games started,
            # so re-computing here ensures the re-rendered HTML shows correct badges.
            _update_lock_flags(final_singles)
            _update_lock_flags(final_singles_display)
            _update_lock_flags(final_props)
            _update_lock_flags(final_props_display)

            # Hydrate narrative/context for picks saved before the card context feature
            final_singles_display = [_hydrate_bet(d) for d in final_singles_display]
            final_singles         = [_hydrate_bet(d) for d in final_singles]
            # Exposure gate on the code_only re-render too. State written
            # before the cap existed holds uncapped stakes, and a re-render is
            # exactly when such a file is read back. Idempotent — a no-op on
            # state that was already bounded.
            _cap_daily_exposure_safe(final_singles, final_parlays, label="code_only")
            final_props_display   = [_hydrate_prop(d) for d in final_props_display]
            final_props           = [_hydrate_prop(d) for d in final_props]
            final_mls_display     = [_hydrate_bet(d) for d in final_mls_display]
            final_wnba_display    = [_hydrate_bet(d) for d in final_wnba_display]
            final_ipl_display     = [_hydrate_bet(d) for d in final_ipl_display]
            final_wc_display      = [_hydrate_bet(d) for d in final_wc_display]
            final_ligamx_display  = [_hydrate_bet(d) for d in final_ligamx_display]
            final_cfb_display     = [_hydrate_bet(d) for d in final_cfb_display]

            report_data = build_report(
                run_date=today,
                singles=final_singles,
                singles_display=final_singles_display,
                parlays=final_parlays,
                props=final_props,
                props_display=final_props_display,
                nba_game_count=state.get("nba_game_count", 0),
                mlb_game_count=state.get("mlb_game_count", 0),
                nfl_game_count=state.get("nfl_game_count", 0),
                nhl_game_count=state.get("nhl_game_count", 0),
                ipl_game_count=state.get("ipl_game_count", 0),
                ipl_games_analyzed=state.get("ipl_games_analyzed", state.get("ipl_game_count", 0)),
                ipl_display=final_ipl_display,
                wnba_game_count=state.get("wnba_game_count", 0),
                wnba_display=final_wnba_display,
                mls_display=final_mls_display,
                mls_game_count=state.get("mls_game_count", 0),
                wc_display=final_wc_display,
                wc_game_count=state.get("wc_game_count", 0),
                ligamx_display=final_ligamx_display,
                ligamx_game_count=state.get("ligamx_game_count", 0),
                cfb_display=final_cfb_display,
                cfb_game_count=state.get("cfb_game_count", 0),
                errors=errors,
                change_warnings=change_warnings,
                odds_api_credits=saved_credits,
            )
            template_dir = Path(__file__).parent / "report" / "templates"
            jinja_env    = Environment(loader=FileSystemLoader(str(template_dir)))
            template     = jinja_env.get_template("report.html")
            html         = template.render(report=report_data)

            out_dir  = Path(REPORT_DIR)
            out_dir.mkdir(exist_ok=True)
            out_path = out_dir / REPORT_FILE
            out_path.write_text(html, encoding="utf-8")
            logger.info(f"Report written to {out_path} (code-only)")

            try:
                spa_template = jinja_env.get_template("report_spa.html")
                spa_html     = spa_template.render(report=report_data)
                spa_path     = out_dir / "index_spa.html"
                spa_path.write_text(spa_html, encoding="utf-8")
                logger.info(f"SPA report written to {spa_path} (code-only)")
            except Exception as e:
                logger.warning(f"SPA render skipped: {e}")

            _write_sw(out_dir, today)
            bet_count = len(final_singles) + len(final_parlays)
            if send_email:
                send_report(html, today, bet_count)
            return bet_count
        else:
            logger.warning("Code-only mode requested but no state file found for today — running full analysis")

    # ------------------------------------------------------------------ #
    #  Settle yesterday's picks (idempotent — skips already-settled bets)
    # ------------------------------------------------------------------ #
    try:
        settled = check_and_settle(today)
        if settled:
            logger.info(f"Outcome settlement: {settled} pick(s) closed from yesterday")
    except Exception as e:
        logger.warning(f"Outcome settlement failed (non-fatal): {e}")

    try:
        settled_props = check_and_settle_props(today)
        if settled_props:
            logger.info(f"Prop settlement: {settled_props} prop(s) closed from yesterday")
    except Exception as e:
        logger.warning(f"Prop settlement failed (non-fatal): {e}")

    # Prop CANDIDATE log (every prop scored, made and rejected, with matchup
    # features) — graded from the same box scores. Analysis-only; separate
    # from the shadow log so it can never touch calibration. Dec 2 2026.
    try:
        from src.state.prop_log import settle as _settle_prop_log
        _settle_prop_log(today)
    except Exception as e:
        logger.warning(f"Prop candidate log settlement failed (non-fatal): {e}")
    # Alternate-line log (every Kalshi spread/total rung priced). Analysis
    # and display only. Dec 6 2026.
    try:
        from src.state.alt_log import settle as _settle_alt_log
        _settle_alt_log(today)
    except Exception as e:
        logger.warning(f"Alt-line log settlement failed (non-fatal): {e}")
    # Prop Kalshi CLV self-heal: the nightly snapshot captures most of it, this
    # repairs late-finishing games and failed nights (3-day window, 3 attempts
    # per row). Display/analysis only. Dec 2 2026.
    try:
        from datetime import timedelta as _ptd
        from src.data.kalshi_clv import update_prop_log_kalshi_clv as _prop_clv
        logger.info(f"Prop Kalshi CLV (self-heal): "
                    f"{_prop_clv(since=(today - _ptd(days=3)).isoformat())}")
    except Exception as e:
        logger.warning(f"Prop Kalshi CLV failed (non-fatal): {e}")

    # NHL: date-based settlement (games finish overnight, well before 9am run)
    try:
        settled_nhl = check_and_settle_watchlist(today)
        if settled_nhl:
            logger.info(f"NHL watchlist settlement: {settled_nhl} pick(s) closed from yesterday")
    except Exception as e:
        logger.warning(f"NHL watchlist settlement failed (non-fatal): {e}")

    # IPL (+ future rolling-pending leagues): settle any picks whose games are now final
    _now_utc = datetime.now(timezone.utc)
    try:
        settled_pending = settle_watchlist_pending(_now_utc)
        if settled_pending:
            logger.info(f"Rolling pending settlement: {settled_pending} pick(s) settled")
    except Exception as e:
        logger.warning(f"Rolling pending settlement failed (non-fatal): {e}")

    # Shadow log: propagate outcomes from the now-updated history files into
    # matching shadow log entries (calibration data). Runs AFTER all existing
    # settlers so it picks up the freshest outcomes. Non-fatal — never blocks
    # the report if it fails.
    try:
        from src.state.shadow_log import settle_from_history
        _settled_shadow = settle_from_history()
        if _settled_shadow:
            logger.info(f"Shadow log settlement: {_settled_shadow} entries closed from yesterday")
    except Exception as _e_shadow_settle:
        logger.warning(f"Shadow log settlement failed (non-fatal): {_e_shadow_settle}")

    # Shadow ESPN settlement: settle shadow-only display picks (displayed_in_top=False)
    # that never appear in history.json because they weren't budget-allocated.
    # This closes the n_total vs n_settled gap in the calibration panel.
    # Uses the same ESPN infrastructure as check_and_settle / check_and_settle_watchlist.
    try:
        from src.state.shadow_log import settle_shadow_from_espn
        _settled_espn = settle_shadow_from_espn(today)
        if _settled_espn:
            logger.info(f"Shadow ESPN settlement: {_settled_espn} display-only entries settled")
    except Exception as _e_espn_settle:
        logger.warning(f"Shadow ESPN settlement failed (non-fatal): {_e_espn_settle}")

    # Decision-log settlement: grade candidate OUTCOMES (both sides, rejected too)
    # from ESPN final scores. Isolated/additive — never touches the settlement
    # above. Outcomes are backfillable from historical scores, so a missed night
    # self-heals on any later run.
    try:
        from src.state.decision_log import settle_decision_from_scores
        _settled_dec = settle_decision_from_scores(today)
        if _settled_dec:
            logger.info(f"Decision-log settlement: {_settled_dec} candidate(s) graded")
    except Exception as _e_dec_settle:
        logger.warning(f"Decision-log settlement failed (non-fatal): {_e_dec_settle}")

    # CLV capture (self-healing): stamp closing-line probabilities onto any
    # recent shadow log entries still missing them. The historical archive
    # persists, so this pass repairs nights where the results-snapshot run
    # failed or timed out — late data, never lost data. Non-fatal.
    # Set DISABLE_CLV_STAMPING=true in GitHub Actions variables to skip when
    # near Odds API monthly quota.
    # Odds API CLV is OFF by default from Aug 25 2026: Kalshi supplies CLV
    # free (and is the ONLY source for F5), while this feed was ~54% of daily
    # credits. Existing sportsbook CLV history is KEPT, never erased — the
    # governor falls back to it for anything before Kalshi's 2026-06-18
    # retention boundary. Set ENABLE_ODDS_API_CLV=true to resume the paid feed.
    _clv_disabled = (os.environ.get("DISABLE_CLV_STAMPING", "").lower() in ("1", "true", "yes")
                     or os.environ.get("ENABLE_ODDS_API_CLV", "false").lower() != "true")
    if _clv_disabled:
        logger.info("CLV stamping disabled via DISABLE_CLV_STAMPING — skipping self-heal")
    else:
        try:
            from src.data.closing_lines import update_all_clv
            _clv_summary = update_all_clv(max_credits=800, lookback_days=7)
            if _clv_summary.get("stamped"):
                logger.info(f"CLV self-heal: {_clv_summary}")
        except Exception as _e_clv:
            logger.warning(f"CLV self-heal failed (non-fatal): {_e_clv}")

    # Cap auto-relaxation: counterfactual analysis on cap-fired picks decides
    # whether each credibility cap should widen, tighten, or stay. Throttled
    # to once per 30 days per cap with hard safety bounds (±5% to ±30%).
    # Runs after shadow log settlement so it has the freshest outcomes.
    # Non-fatal — falls back to constant cap values if anything fails.
    try:
        from src.state.cap_state import evaluate_and_adjust_caps
        _cap_adjusts = evaluate_and_adjust_caps()
        if _cap_adjusts:
            logger.info(f"Cap auto-adjustment: {_cap_adjusts} cap(s) updated")
    except Exception as _e_cap_eval:
        logger.warning(f"Cap auto-adjustment failed (non-fatal): {_e_cap_eval}")

    # Model-output sanity: does what the model produced look like a model, or
    # like a broken input? Every other automated check here asks "is data
    # flowing" — this asks "is the output plausible". Backtested against the
    # MLS xGF bug, it fires on 2026-07-15 with three independent high-severity
    # signals, against a bug that actually ran undetected from May to October.
    # DETECTS ONLY — never gates money. Routing is the CLV governor's job and
    # the user's decision; a noisy detector wired to the budget could silently
    # kill a healthy market, which is the failure this exists to prevent.
    try:
        import json as _json
        from pathlib import Path as _P
        from src.state.model_sanity import evaluate as _sanity, findings_for_log
        _sr = []
        _sd = _P("state/shadow_log")
        if _sd.exists():
            for _f in sorted(_sd.glob("*.json")):
                try:
                    _sr.extend((_json.load(open(_f)).get("entries") or {}).values())
                except Exception:
                    continue
        _sanity_res = _sanity(_sr, today=today)
        for _line in findings_for_log(_sanity_res):
            logger.warning(_line)
        if _sanity_res.get("findings"):
            logger.info(f"Model sanity: {len(_sanity_res['findings'])} finding(s) "
                        f"across {_sanity_res.get('checked_markets')} markets")
    except Exception as _e_sanity:
        logger.warning(f"Model sanity check failed (non-fatal): {_e_sanity}")

    if not ODDS_API_KEY:
        logger.error("ODDS_API_KEY is not set.")
        errors.append("ODDS_API_KEY missing — odds data unavailable. Set the secret in GitHub.")

    # ------------------------------------------------------------------ #
    #  Sport analysis — registry-driven loop
    #
    #  Capability flags (SportCapabilities) route each sport's output:
    #    enters_budget      → qualifying picks enter all_singles_raw (budget pool)
    #    in_main_display_pool → display picks enter all_display_raw (main card)
    #    has_props          → sport.fetch_props() called; results enter props pools
    #    own-tile sports    → picks stored in own_display[slug] instead
    #
    #  Adding a new sport: create the module, register it in REGISTRY,
    #  add it to SPORT_MODULES at the top of this file. No other edits needed.
    # ------------------------------------------------------------------ #
    all_singles_raw:   list = []   # budget picks (edge >= MIN_EDGE) → budget pool + parlays
    all_display_raw:   list = []   # main display pool (budget sports + NHL)
    props_raw:         list = []   # qualified props for P&L tracking
    props_display_raw: list = []   # all positive-EV props for display
    price_sources: dict = {}   # slug -> which feed priced it today
    game_counts:       dict = {}   # slug → int  (0 if skipped / out of season)
    own_display:       dict = {}   # slug → list[BetRecommendation]  (own-tile sports)
    ipl_games_analyzed: int = 0   # raw Odds API game count, captured before pending override

    for slug, entry in REGISTRY.items():
        if slug not in leagues:
            continue
        caps = entry.caps
        if caps.active_months and today.month not in caps.active_months:
            logger.info(f"{entry.label} is out of season — skipping")
            continue

        module = SPORT_MODULES[slug]
        logger.info(f"=== {entry.label} Analysis ===")

        # Price source routing (Oct 27 2026). Kalshi is now PRIMARY for every
        # sport it can price end-to-end; CFB/IPL/WC keep the Odds API because
        # Kalshi cannot discover them (no static team map / no markets at all).
        # Falls back to the Odds API rather than producing a silent empty slate.
        from src.data.kalshi_pricing import (fetch_games_routed as _route,
                                              price_source_for as _price_source_for)
        games, _price_src, _fell_back = _route(
            slug, module, today_str, odds_key_available=bool(ODDS_API_KEY))
        price_sources[slug] = {"source": _price_src, "fell_back": _fell_back}

        # ⚠️ `get_last_api_error()` is MODULE-GLOBAL and stays set until the next
        # Odds API call. A Kalshi-priced sport with a genuinely empty slate would
        # otherwise inherit the PREVIOUS sport's error and report a failure it
        # never had — Liga MX did exactly that on Oct 29 2026, wearing CFB's dead
        # key on a day it simply had no fixtures. Only a sport that actually
        # called the Odds API may claim its errors.
        _api_err = get_last_api_error() if _price_src == "oddsapi" else None

        if _fell_back:
            if _api_err:
                # The precise cause beats the generic one — and say it ONCE.
                errors.append(f"{entry.label} odds unavailable: {_api_err}")
            elif _price_source_for(slug) == "kalshi":
                errors.append(
                    f"{entry.label}: Kalshi produced no games — "
                    f"{'fell back to the Odds API' if _price_src == 'oddsapi' else 'NO PRICES AVAILABLE'}")
            else:
                # Never routed to Kalshi in the first place: saying "Kalshi
                # produced no games" here points the reader at the wrong system.
                errors.append(
                    f"{entry.label}: the Odds API returned no games but ESPN lists "
                    f"some — check the ODDS_API_KEY secret")

        # Per-game season types (ESPN): stamps season_game_type so analyzers
        # apply playoff treatment per GAME instead of per calendar window, and
        # exhibition games (preseason / All-Star) are refused entirely — no
        # stats model is meaningful there. Unstamped games fall back to the
        # legacy calendar windows. Non-fatal.
        try:
            from src.data.game_types import stamp_game_types
            stamp_game_types(games, slug, today_str)
            _exhib = [g for g in games if g.get("season_game_type") == "exhibition"]
            if _exhib:
                logger.info(f"{entry.label}: skipping {len(_exhib)} exhibition game(s)")
                games = [g for g in games if g.get("season_game_type") != "exhibition"]
        except Exception as _e_gt:
            logger.warning(f"Game-type stamping failed (non-fatal): {_e_gt}")

        game_counts[slug] = len(games)

        # Surface prop-line API errors before checking game count.
        # ⚠️ Scoped to the ODDS API path because `get_last_api_error()` reports
        # Odds API errors specifically — on a Kalshi slate it would attach a
        # stale or unrelated error to a prop set that is fine. Kalshi props
        # have their own reporting in `kalshi_props.fetch_props_for_games`.
        # (This comment previously claimed props were an Odds-API-only feature.
        # They are not: Kalshi lists all eleven markets we model. See the price
        # source section in CLAUDE.md.)
        if (caps.has_props and games and _price_src == "oddsapi"
                and not any(g.get("player_props") for g in games)):
            _prop_err = get_last_api_error()
            if _prop_err:
                errors.append(f"{entry.label} player props unavailable: {_prop_err}")

        if not games:
            if _api_err and not _fell_back:
                errors.append(f"{entry.label} odds unavailable: {_api_err}")
            continue

        ctx         = module.fetch_context(today_str, games)
        display_raw = module.analyze_games(games, ctx)

        # Game-note chip ("Music City Bowl · knockout") for EVERY sport, display
        # only. Analyzers that call _stamp_recs_calibration already set it;
        # CFB and MLB F5 do not, so their cards showed no chip while the alt
        # card for the same game did (Dec 30 2026). Fill gaps here, once, for
        # all sports — never a per-analyzer fix.
        try:
            from src.data.game_note import label as _gn_label
            _gn_by_game = {
                f"{_g.get('away_team','')} @ {_g.get('home_team','')}": _gn_label(_g)
                for _g in games
            }
            for _r in display_raw or []:
                if not getattr(_r, "game_note", ""):
                    _gn = _gn_by_game.get(getattr(_r, "game", ""), "")
                    if _gn:
                        _r.game_note = _gn
        except Exception as _gn_e:
            logger.warning(f"{entry.label} game-note stamp failed: {_gn_e}")

        # Decision-log capture — archive EVERY evaluated candidate (both sides of
        # every market, made or rejected) + the model inputs behind it, so CLV and
        # outcomes can later be measured for rejected picks too. Analyzers stamp
        # game["_decision"] = {"features": {...}, "candidates": [...]}; sports not
        # yet wired simply have no _decision key. Fully non-fatal.
        try:
            from src.state.decision_log import record_candidates as _record_decision
            for _g in games:
                _dec = _g.get("_decision")
                if not _dec or not _dec.get("candidates"):
                    continue
                _record_decision(
                    run_date=today, sport=slug.upper(),
                    game=f"{_g.get('away_team','')} @ {_g.get('home_team','')}",
                    commence_time=_g.get("commence_time", ""),
                    home_team=_g.get("home_team", ""), away_team=_g.get("away_team", ""),
                    candidates=_dec["candidates"], features=_dec.get("features"),
                )
        except Exception as _dec_err:
            logger.warning(f"Decision-log capture failed (non-fatal): {_dec_err}")

        # Alternate lines (Dec 6 2026) — price every Kalshi spread/total rung
        # with our projected centre and the market's own width; display-and-log
        # only (src/models/alt_lines.py). Needs the ladders the Kalshi price
        # path attaches, so Odds-API-priced sports simply score nothing.
        try:
            from src.models.alt_lines import score_game as _alt_score, select as _alt_select
            from src.state.alt_log import record as _alt_record
            _alt_rows = [r for _g in games for r in _alt_score(slug.upper(), _g)]
            if _alt_rows:
                _alt_shown = _alt_select(_alt_rows)
                _alt_record(today, _alt_rows)
                logger.info(f"{slug.upper()} alternate lines: {len(_alt_rows)} rung-sides "
                            f"priced, {sum(r['qualifies'] for r in _alt_rows)} qualify, "
                            f"{len(_alt_shown)} shown")
        except Exception as _alt_err:
            logger.warning(f"Alternate-line scoring failed (non-fatal): {_alt_err}")

        # Kalshi pricing trial (Oct 2026) — BEHIND THE SCENES, logs only.
        # The card above is priced by the Odds API exactly as before; this
        # records whether pricing the SAME slate off Kalshi alone would have
        # produced a complete, sane line set. Price AGREEMENT is already settled
        # by 9,698 decision-log rows carrying both prices, so this measures only
        # the half that has never run: discovery and completeness. Costs no Odds
        # API credits (Kalshi is free) and cannot affect the card.
        try:
            from src.data.kalshi_pricing import record_coverage as _kp_cov
            _kp_cov(today, slug, odds_games=games)
        except Exception as _kp_err:
            logger.warning(f"Kalshi coverage trial failed (non-fatal): {_kp_err}")

        # Card comparison — the decisive half of the trial. Re-runs THIS sport's
        # analyzer over Kalshi-priced games with the SAME context, so the only
        # variable is the price source, and logs whether the same bets come out.
        # Still behind the scenes: the card above is untouched.
        # ⚠️ Does NOT replay budget routing (slot limits, one-per-game, CLV
        # gates, Kelly) — those run ACROSS sports in this loop and cannot be
        # reproduced per sport. See compare_picks().
        try:
            from src.data.kalshi_pricing import record_card_comparison as _kp_card
            _kp_card(today, slug, module, ctx, display_raw)
        except Exception as _kc_err:
            logger.warning(f"Kalshi card comparison failed (non-fatal): {_kc_err}")

        # Honest confidence: downgrade HIGH picks whose calibrated edge no longer
        # clears the HIGH bar (overconfident markets like totals), so they don't
        # jump the confidence-first slot queue ahead of better-calibrated picks.
        _recalibrate_confidence(display_raw)
        # Kelly stakes sized on calibrated probabilities (no-op in Phase 0)
        _resize_with_calibrated_probs(display_raw)
        # Budget gate uses the CALIBRATED edge — a market the calibration layer has
        # learned to distrust (ratio < 1) must clear MIN_EDGE on its shrunk edge,
        # not its inflated raw edge. Phase 0 ratio = 1.0 → identical to before.
        qualifying  = [r for r in display_raw if _effective_edge_safe(r) >= MIN_EDGE]

        # Route display picks based on capability flags
        if caps.in_main_display_pool:
            all_display_raw.extend(display_raw)
            if caps.enters_budget:
                # CLV governor: markets with an earned negative closing-line
                # record are excluded from real money. Display pools are
                # untouched — gated markets keep logging so they can recover.
                # num_contracts > 0 mirrors the analyzers' own creation gate —
                # a pick whose calibrated-prob resize zeroed its stake carries
                # no money and must not occupy a budget slot.
                # BUDGET_MIN_EDGE (Jul 4 2026): real money requires a larger
                # effective edge than display — sub-5% edges showed no
                # win-rate relationship. Display pools keep MIN_EDGE.
                # ⚠️ Stamped, not just filtered. A pick that fails one of these
                # gates still appears in its sport tab, where it used to carry
                # no sign that the system had declined to bet it — so the tab
                # showed "Detroit Pistons -7.5" while the card showed the
                # moneyline, with nothing to explain the difference (user
                # question, Oct 30 2026). Someone reading the tab as a list of
                # bets could stake a pick the governor had refused. The reason
                # now travels with the rec into the display dicts.
                for r in qualifying:
                    _why = _budget_block_reason(r)
                    try:
                        r.budget_block = _why
                    except Exception:
                        pass
                    if _why is None:
                        all_singles_raw.append(r)
        else:
            own_display[slug] = qualifying    # IPL / WNBA / MLS → own tile (same MIN_EDGE gate)

        # Collect props (only if sport has them)
        _sport_props_raw = []
        if caps.has_props:
            _sport_props_raw      = module.fetch_props(games, ctx, min_edge=MIN_EDGE)
            _sport_props_display  = module.fetch_props(games, ctx, min_edge=0.0)
            _recalibrate_confidence(_sport_props_raw)
            _recalibrate_confidence(_sport_props_display)
            props_raw.extend(_sport_props_raw)
            props_display_raw.extend(_sport_props_display)

        _prop_str = f" | {len(_sport_props_raw)} prop pick(s)" if caps.has_props else ""
        logger.info(
            f"{entry.label}: {len(qualifying)} qualifying edge(s) ({len(display_raw)} total) "
            f"across {game_counts[slug]} games{_prop_str}"
        )

    # Extract named game counts — used by state management and build_report.
    # Phase 5 will generalise these into registry-driven dicts.
    nba_game_count  = game_counts.get("nba", 0)
    mlb_game_count  = game_counts.get("mlb", 0)
    nfl_game_count  = game_counts.get("nfl", 0)
    nhl_game_count  = game_counts.get("nhl", 0)
    ipl_game_count  = game_counts.get("ipl", 0)
    wnba_game_count = game_counts.get("wnba", 0)
    mls_game_count  = game_counts.get("mls", 0)
    wc_game_count   = game_counts.get("wc", 0)
    ligamx_game_count = game_counts.get("ligamx", 0)
    cfb_game_count    = game_counts.get("cfb", 0)

    # Extract named display lists for own-tile sports (IPL / WNBA / MLS / WC).
    ipl_display_raw  = own_display.get("ipl",  [])
    wnba_display_raw = own_display.get("wnba", [])
    mls_display_raw  = own_display.get("mls",  [])
    wc_display_raw   = own_display.get("wc",   [])

    # ------------------------------------------------------------------ #
    #  Build parlays — budget-qualifying picks only (edge >= MIN_EDGE).
    #  all_singles_raw and props pools are already assembled by the loop.
    # ------------------------------------------------------------------ #
    # Parlays size off the SAME rolling bankroll as singles (see build_parlays).
    parlays_raw = build_parlays(all_singles_raw, bankroll=_rolling_bankroll())

    # ------------------------------------------------------------------ #
    #  Serialise to dicts (template-ready + state-storable)
    # ------------------------------------------------------------------ #
    _sorted_raw   = sorted(all_singles_raw, key=_slot_sort_key)

    # Dedup: one bet per (game, team/direction) — keep only the higher-edge one
    # when the same underlying bet appears twice (e.g. after a line move).
    # • ML/Spread: keyed by (game, team-we're-backing)
    # • Total:     keyed by (game, "over"/"under") — line moves create a new pick
    #              label but it's still the same over/under bet on the same game.
    _seen_game_bet: set = set()
    _deduped_raw = []
    for _r in _sorted_raw:
        if _r.bet_type in ("Moneyline", "Spread"):
            _team = next(
                (t for t in [_r.home_team, _r.away_team] if _r.pick.startswith(t)),
                _r.pick,
            )
            _key = (_r.game, _team)
        elif _r.bet_type == "Total":
            _direction = "over" if "Over" in _r.pick or "over" in _r.pick else "under"
            _key = (_r.game, _direction)
        else:
            _key = (_r.game, _r.pick)   # fallback — exact match
        if _key in _seen_game_bet:
            continue
        _seen_game_bet.add(_key)
        _deduped_raw.append(_r)

    def _to_dict_with_eff(r) -> dict:
        """bet_to_dict + stamp effective_edge and the budget verdict.

        `budget_block` travels into the display dicts so a sport tab can say
        why a pick it is showing is not on the money card. Watchlist sports
        never route to money, so the reason is meaningless there and is only
        carried for budget sports.
        """
        d = bet_to_dict(r)
        d["effective_edge"] = round(_effective_edge_safe(r), 6)
        _blk = getattr(r, "budget_block", None)
        if _blk:
            d["budget_block"] = _blk
        return d

    # One budget bet per GAME (Aug 10 2026). The dedup above keys on
    # (game, team/direction), so it still allowed two picks on one game from
    # DIFFERENT markets — the card shipped "Athletics +1.5" alongside "Rays ML",
    # near-opposite bets that both win only if the Rays win by exactly 1. Two
    # picks on one game are correlated by construction; keep the best-ranked one
    # (the list is already in _slot_sort_key order) and let the freed slot go to
    # the next game. Budget only — display pools still show every qualifying
    # pick, so nothing disappears from the tab.
    _per_game: dict = {}
    _budget_pool = []
    for _r in _deduped_raw:
        _n = _per_game.get(_r.game, 0)
        if _n >= MAX_BUDGET_BETS_PER_GAME:
            continue
        _per_game[_r.game] = _n + 1
        _budget_pool.append(_r)

    fresh_singles = [_to_dict_with_eff(r) for r in _budget_pool[:MAX_SINGLE_BETS]]
    # Full uncapped list — passed to merge_picks so signal refresh works even for
    # bets that dropped out of the top-5 since the morning run.
    fresh_singles_all = [_to_dict_with_eff(r) for r in _deduped_raw]
    fresh_parlays = [parlay_to_dict(p) for p in parlays_raw]
    # Bound the day BEFORE state is written, so a re-run's cached picks carry
    # capped stakes too. Applied again after merge_picks below — the cap is
    # idempotent, so the second pass is a no-op unless the merge changed the card.
    _cap_daily_exposure_safe(fresh_singles, fresh_parlays, label="fresh")
    # Cap props at MAX_PROPS_PER_SPORT per sport before saving to state.
    # Without this cap, when min_edge is explicitly passed to fetch_props() the
    # analyzer's internal [:6] guard is bypassed and all qualifying props are
    # returned — which can be 100+ for MLB — bloating the state and causing
    # mass re-settlement on subsequent runs.
    _props_sorted = sorted(props_raw, key=_slot_sort_key)
    _props_sport_counts: dict = {}
    _props_capped: list = []
    for _pr in _props_sorted:
        _ps = getattr(_pr, "sport", "")
        if _props_sport_counts.get(_ps, 0) < MAX_PROPS_PER_SPORT:
            _props_capped.append(_pr)
            _props_sport_counts[_ps] = _props_sport_counts.get(_ps, 0) + 1
    fresh_props   = [prop_to_dict(p) for p in _props_capped]

    # Display picks — all positive-EV bets (no MIN_EDGE gate), deduplicated per sport.
    # Used for per-league section cards; budget allocation still uses fresh_singles.
    _display_sorted = sorted(all_display_raw, key=_slot_sort_key)
    _display_seen: set = set()
    _display_deduped = []
    for _r in _display_sorted:
        if _r.bet_type in ("Moneyline", "Spread"):
            _team = next(
                (t for t in [_r.home_team, _r.away_team] if _r.pick.startswith(t)),
                _r.pick,
            )
            _dkey = (_r.sport, _r.game, _team)
        elif _r.bet_type == "Total":
            _direction = "over" if "Over" in _r.pick or "over" in _r.pick else "under"
            _dkey = (_r.sport, _r.game, _direction)
        else:
            _dkey = (_r.sport, _r.game, _r.pick)
        if _dkey not in _display_seen:
            _display_seen.add(_dkey)
            _display_deduped.append(_r)
    # PWA display gate: hide totals/draws + sub-floor longshots from the cards
    # (still fully recorded in the shadow + decision logs above — display only).
    fresh_singles_display = [
        _to_dict_with_eff(r) for r in _display_deduped if _pwa_display_eligible(r)
    ]

    # Display props — all positive-EV props (no MIN_PROP_EDGE gate).
    fresh_props_display = [prop_to_dict(p) for p in props_display_raw]

    # Own-tile display picks — serialised per sport (IPL / WNBA / MLS / future sports).
    # IPL pending section will overwrite fresh_own_displays["ipl"] below.
    # Cap non-IPL own-tile sports at MAX_SINGLE_BETS (top 5) — without this cap
    # WNBA/MLS can produce 40+ picks that clutter their tile sections.
    # Own-tile display gate: same PWA filter (totals/draws + sub-floor longshots
    # hidden from the WC/MLS/WNBA/IPL tabs) applied BEFORE the cap so hidden picks
    # don't waste a tile slot. `own_display` itself stays full for the logs.
    # ONE PICK PER GAME on the watchlist tiles too (Sep 11 2026). The CFB tab
    # shipped "Kansas Jayhawks" ML alongside "Kansas Jayhawks +5.5" off a single
    # projected 26-26 game: the same directional view twice, and NESTED — every
    # world where the moneyline wins is a world where +5.5 also wins, so the
    # pair adds risk without adding information. Keep the best-ranked one (the
    # list is already in _slot_sort_key order), exactly as the budget card has
    # done since Aug 10.
    #
    # Measurement is unaffected: `own_display` itself stays FULL and is what
    # feeds the shadow log below, and the decision log records both sides of
    # every market regardless. Only the card is thinned — so validation samples
    # keep accruing at the same rate, and they stop double-counting two
    # near-identical bets as two independent observations.
    def _one_per_game(recs: list, slug: str = "") -> list:
        # IPL is exempt: its tile is rebuilt from the rolling pending file just
        # below, and its picks are tracked per match over several days.
        if slug == "ipl":
            return recs
        seen: dict = {}
        out = []
        for r in recs:
            n = seen.get(r.game, 0)
            if n >= MAX_BUDGET_BETS_PER_GAME:
                continue
            seen[r.game] = n + 1
            out.append(r)
        return out

    fresh_own_displays: dict[str, list] = {
        slug: [_to_dict_with_eff(r)
               for r in _one_per_game(
                   [r for r in sorted(raw, key=_slot_sort_key)
                    if _pwa_display_eligible(r)], slug)]
              [:MAX_SINGLE_BETS if slug != "ipl" else len(raw)]
        for slug, raw in own_display.items()
    }
    # Named aliases — kept for backward-compat with the IPL pending section,
    # carry-forward logic, hydration, and build_report parameters.
    fresh_ipl_display  = fresh_own_displays.get("ipl",  [])
    fresh_wnba_display = fresh_own_displays.get("wnba", [])
    fresh_mls_display  = fresh_own_displays.get("mls",  [])
    fresh_wc_display   = fresh_own_displays.get("wc",   [])
    fresh_ligamx_display = fresh_own_displays.get("ligamx", [])
    fresh_cfb_display    = fresh_own_displays.get("cfb",    [])

    # Which feed priced each sport today. Logged every run so a silent switch
    # back to the Odds API — or a sport losing its price source entirely — is
    # visible in the run log rather than only in a missing tile.
    if price_sources:
        _k = sorted(k for k, v in price_sources.items() if v["source"] == "kalshi")
        _o = sorted(k for k, v in price_sources.items() if v["source"] == "oddsapi")
        _fb = sorted(k for k, v in price_sources.items() if v["fell_back"])
        logger.info(f"PRICE SOURCE — kalshi: {_k or 'none'} | oddsapi: {_o or 'none'}")
        if _fb:
            logger.warning(f"PRICE SOURCE FALLBACK fired for: {_fb}")

    # ------------------------------------------------------------------ #
    #  Shadow log — calibration data foundation.
    #  Records every pick the model produced (not just the top-5 displayed)
    #  so the calibration engine can later learn per-sport realised hit
    #  rates and auto-adjust edges. Idempotent across re-runs (stable keys);
    #  entries are frozen once commence_time passes. Failure here is
    #  non-fatal and never blocks the report.
    # ------------------------------------------------------------------ #
    try:
        from src.state.shadow_log import record_picks, compute_top_keys

        # Picks that made the top-5 display slot (singles + per-sport own tiles).
        # Used to mark `displayed_in_top` so we can later analyse whether
        # displayed picks outperform shadow-only picks.
        # Mirror the budget card exactly (one bet per game), so the shadow log's
        # displayed_in_top flag keeps meaning "this actually made the card".
        # ⚠️ The watchlist arm MUST be built the same way `fresh_own_displays`
        # is, or the flag stops meaning what its name says. It used to take
        # `sorted(_raw)[:cap]` directly — skipping both `_pwa_display_eligible`
        # and `_one_per_game` — so the shadow log marked picks as displayed that
        # the tile never showed: 51 phantom same-game pairs between Aug 11 and
        # Oct 28 2026, all watchlist, while the money card had none. Anything
        # that segments on `displayed_in_top` (CLV-by-market, tile analysis)
        # silently read those. Budget and watchlist now share one definition.
        _top_displayed_recs = list(_budget_pool[:MAX_SINGLE_BETS])
        for _slug, _raw in own_display.items():
            _cap = len(_raw) if _slug == "ipl" else MAX_SINGLE_BETS
            _top_displayed_recs.extend(
                _one_per_game(
                    [r for r in sorted(_raw, key=_slot_sort_key)
                     if _pwa_display_eligible(r)], _slug)[:_cap])
        _top_keys = compute_top_keys(_top_displayed_recs, today)

        # Pool of ALL picks the model produced (top-5 + the rest).
        # We dedup by stable key inside record_picks(), so passing the union
        # of every source is safe and ensures we don't miss anything.
        _shadow_pool = []
        _shadow_pool.extend(all_display_raw)        # NBA/MLB/NFL/NHL display
        for _raw in own_display.values():           # IPL/WNBA/MLS
            _shadow_pool.extend(_raw)
        _shadow_pool.extend(props_display_raw)      # all positive-EV props

        record_picks(_shadow_pool, today, displayed_top_keys=_top_keys)
    except Exception as _shadow_err:
        # Defence in depth — record_picks() already swallows internals,
        # but catch anything that escapes (e.g. import errors).
        logger.error(f"Shadow log integration failed (non-fatal): {_shadow_err}")

    # ------------------------------------------------------------------ #
    #  Execution log — the Kalshi book we would actually buy against.
    #  Robinhood's sports contracts ARE Kalshi, and the app shows Kalshi's raw
    #  ask, so this is the real purchase price. We pay ask + $0.02 in fees,
    #  ~2pp over fair on a coin flip, while our measured edge is ~0 — which is
    #  most of the loss. This records the book so we can measure what buying at
    #  the BID instead would have done, and how much adverse selection takes
    #  back. Pure measurement: it never touches the card, sizing, or routing.
    #  Isolated + kill-switched (ENABLE_KALSHI_SNAPSHOT=false) — the Aug 6
    #  outage came from letting a speculative feed sit in the critical path.
    # ------------------------------------------------------------------ #
    try:
        from src.data.kalshi import snapshot as _kalshi_snapshot
        from src.state.execution_log import record_snapshot as _record_exec

        _budget_keys = {(d.get("game"), d.get("bet_type"), d.get("pick"))
                        for d in fresh_singles}
        _exec_picks = []
        _seen_exec = set()
        for _d in fresh_singles + fresh_singles_all:
            _k = (_d.get("game"), _d.get("bet_type"), _d.get("pick"))
            if _k in _seen_exec:
                continue
            _seen_exec.add(_k)
            _row = dict(_d)
            _row["_in_budget"] = _k in _budget_keys
            _exec_picks.append(_row)
        # `today` here is a datetime.date, NOT a string — the Kalshi layer keys
        # on ISO date strings (event_date() returns one), so a date object
        # compares unequal to every market and silently matches 0 picks.
        _today_str = today.isoformat() if hasattr(today, "isoformat") else str(today)
        _record_exec(_today_str, _kalshi_snapshot(_exec_picks, _today_str))
    except Exception as _exec_err:
        logger.error(f"Execution log integration failed (non-fatal): {_exec_err}")

    # Kalshi CLV — the closing price of the book we actually trade in, and the
    # ONLY source of F5 closing lines (the Odds API historical endpoint serves
    # no *_1st_5_innings markets at all). Additive: writes kalshi_* fields only,
    # so `clv` / `market_prob_at_close` — which calibration and the CLV governor
    # read — are untouched until we deliberately switch them over.
    try:
        from datetime import timedelta as _ktd
        from src.data.kalshi_clv import update_shadow_log_kalshi_clv as _kclv
        _kclv(since=(today - _ktd(days=10)).isoformat())
        # Candidates too — CLV on REJECTED picks is what the archive is for.
        from src.data.kalshi_clv import update_decision_log_kalshi_clv as _kdclv
        _kdclv(since=(today - _ktd(days=10)).isoformat())
    except Exception as _kclv_err:
        logger.error(f"Kalshi CLV update failed (non-fatal): {_kclv_err}")

    # Settle any earlier picks whose games have started: replay Kalshi's own
    # candlesticks to see whether a resting bid would have filled and where the
    # market closed. Free data, so no credit budget applies.
    try:
        from datetime import timedelta as _td
        from src.data.execution_settle import settle_executions as _settle_exec
        _settle_exec(since=(today - _td(days=10)).isoformat())
    except Exception as _exec_s_err:
        logger.error(f"Execution settle failed (non-fatal): {_exec_s_err}")

    # Persist calibration state for the panel layer. Computed lazily on first
    # call (already used by _slot_sort_key above when applicable), so this
    # mainly writes the snapshot to disk for external inspection / display.
    try:
        from src.state.calibration import persist_state as _persist_calib
        _persist_calib()
    except Exception as _calib_err:
        logger.error(f"Calibration persist failed (non-fatal): {_calib_err}")

    # CLV governor panel snapshot (state/clv_state.json) — read by the report.
    try:
        from src.state.clv_governor import persist_state as _persist_clv
        _persist_clv()
    except Exception as _clv_err:
        logger.error(f"CLV state persist failed (non-fatal): {_clv_err}")

    # Outcome governor snapshot (state/outcome_state.json) — the second gating
    # arm. Persisted every run so a gate, and any active exemption, is visible
    # in the panels rather than only in the run log.
    try:
        from src.state.outcome_governor import persist_state as _persist_outcome
        _persist_outcome()
    except Exception as _og_err:
        logger.error(f"Outcome state persist failed (non-fatal): {_og_err}")

    # ------------------------------------------------------------------ #
    #  IPL rolling pending management
    #  New upcoming picks from today's odds run are merged into the
    #  persistent pending list (state/watchlist_pending.json).  The full
    #  pending list — which may contain both an in-play pick (started but
    #  not yet settled) and a fresh upcoming pick — becomes fresh_ipl_display
    #  so the report always shows the correct live picture.
    # ------------------------------------------------------------------ #
    # Capture the raw Odds API game count BEFORE the pending section
    # overrides game_counts["ipl"] with the number of display picks.
    # This lets the template distinguish "no games today" from "games
    # were analyzed but no edge was found".
    ipl_games_analyzed = game_counts.get("ipl", 0)

    if "ipl" in leagues and today.month in ipl.caps.active_months:
        _wl_pending  = load_watchlist_pending()
        _pending_keys = {p.get("game_key", "") for p in _wl_pending}

        # Add any new upcoming picks the odds run found today (dedup by game_key)
        for _bet in fresh_ipl_display:
            _commence_str = _bet.get("commence_time", "")
            _game_date_str = _commence_str[:10] if len(_commence_str) >= 10 else today.isoformat()
            _game_key = f"{_game_date_str}|{_bet.get('game', '')}"

            if _game_key in _pending_keys:
                continue  # Already being tracked

            # Only add games that haven't started yet — in-progress games would
            # have been added on a prior run; if they're missing from pending it
            # means they were already settled or came from a different API window.
            try:
                _cdt = datetime.fromisoformat(_commence_str.replace("Z", "+00:00"))
                if _cdt <= _now_utc:
                    continue
            except Exception:
                pass

            _wl_pending.append({**_bet, "game_key": _game_key, "sport": "IPL"})
            _pending_keys.add(_game_key)
            logger.info(f"IPL pending: added upcoming pick → {_bet.get('pick')} ({_game_key})")

        # Annotate each pending pick with its current status so the template
        # and JS can show the right badge without extra computation.
        for _p in _wl_pending:
            try:
                _cdt = datetime.fromisoformat(
                    _p.get("commence_time", "").replace("Z", "+00:00")
                )
                _p["status"] = "upcoming" if _cdt > _now_utc else "in_progress"
            except Exception:
                _p["status"] = "in_progress"

        save_watchlist_pending(_wl_pending)

        # Include today's settled picks so the card shows "Match Ended + WON/LOST".
        # Deduplicate by game in case history has multiple records for the same
        # game (e.g. from a buggy settlement run followed by a manual correction).
        # If both WON and LOST exist for the same game, the LOST record wins
        # (manual corrections always change WON→LOST, never the reverse).
        _today_settled_raw = load_watchlist_today_settled("IPL", today)
        _settled_by_game: dict = {}
        for _sr in _today_settled_raw:
            _sg = (_sr.get("game", ""), _sr.get("pick", ""))
            if _sg not in _settled_by_game or _sr.get("result") == "LOST":
                _settled_by_game[_sg] = _sr
        _today_settled = [
            {**r, "status": "settled"}
            for r in _settled_by_game.values()
        ]

        # The report shows all picks: settled (with result) + in-play + upcoming
        fresh_ipl_display = _today_settled + _wl_pending
        ipl_game_count    = len(fresh_ipl_display)
        # Sync so registry-driven save_state picks up the pending-managed values.
        fresh_own_displays["ipl"] = fresh_ipl_display
        game_counts["ipl"]        = ipl_game_count
        logger.info(
            f"IPL pending: {len(_wl_pending)} unsettled pick(s) "
            f"({sum(1 for p in _wl_pending if p.get('status')=='in_progress')} in-play, "
            f"{sum(1 for p in _wl_pending if p.get('status')=='upcoming')} upcoming), "
            f"{len(_today_settled)} settled today"
        )

    # ------------------------------------------------------------------ #
    #  State management — lock morning picks, merge on subsequent runs
    # ------------------------------------------------------------------ #
    state = load_state(today)

    # Default: display picks = fresh picks (first run, or subsequent full run)
    final_props_display = fresh_props_display

    if state is None:
        # ── First run of the day ─────────────────────────────────────────
        logger.info("First run today — saving picks as morning baseline")
        final_singles         = fresh_singles
        final_parlays         = fresh_parlays
        final_props           = fresh_props
        final_singles_display = fresh_singles_display
        change_warnings       = []

        save_state(today, {
            "date":          today.isoformat(),
            "first_run_at":  datetime.now(timezone.utc).isoformat(),
            "singles":       final_singles,
            "singles_display": final_singles_display,
            # Write-once morning backup — never overwritten by afternoon runs.
            # Subsequent runs use this as the preservation baseline so that
            # watchlist picks (NHL, etc.) survive even if afternoon analysis
            # produces zero picks due to context failures.
            "morning_singles_display": final_singles_display,
            "parlays":       final_parlays,
            "props":         final_props,
            "props_display": fresh_props_display,
            "warnings":      [],
            "odds_api_credits": get_api_credits(),
            "ipl_games_analyzed": ipl_games_analyzed,
            # Per-sport game counts — one key per registry sport.
            **{f"{_s}_game_count": game_counts.get(_s, 0) for _s in REGISTRY},
            # Own-tile display picks — one key per own-tile sport.
            # For IPL the pending section has already updated fresh_own_displays["ipl"].
            **{f"{_s}_display": fresh_own_displays.get(_s, [])
               for _s in REGISTRY if not REGISTRY[_s].caps.in_main_display_pool},
            # Write-once morning backups for carry-forward.
            # IPL is excluded — its display is managed by the rolling pending section.
            **{f"morning_{_s}_display": fresh_own_displays.get(_s, [])
               for _s in REGISTRY
               if not REGISTRY[_s].caps.in_main_display_pool
               and not REGISTRY[_s].caps.uses_pending_file},
        })
    else:
        # ── Subsequent run — merge locked picks with new analysis ────────
        mode = "re-evaluate + replace unlocked" if reevaluate else "refresh signals only"
        logger.info(f"Subsequent run — merging with morning baseline ({mode})")
        final_singles, final_parlays, final_props, change_warnings = merge_picks(
            state, fresh_singles, fresh_parlays, fresh_props,
            all_fresh_singles=fresh_singles_all,
            allow_replace=reevaluate,
        )

        # ── Preserve morning display picks for sports where the re-run produced
        # no display picks despite having live odds (game_count > 0).
        # Two common causes:
        #   • Analysis context fetch failed (nhl_ctx errors) → zero picks returned
        #   • The Odds API dropped NHL lines after games started → game_count = 0
        # Rule: if a sport had morning display picks AND games exist in the odds
        # (game_count > 0) but the fresh analysis produced nothing, keep morning.
        # If game_count = 0 (no games today / off-season), do NOT preserve.
        _sports_with_games = {
            REGISTRY[slug].label
            for slug, cnt in game_counts.items()
            if cnt > 0
        }
        # Use the write-once morning backup as the preservation source.
        # Falls back to singles_display for states written before this key existed.
        _morning_display = (
            state.get("morning_singles_display")
            or state.get("singles_display")
            or []
        )
        _morning_sports  = {r.get("sport") for r in _morning_display if r.get("sport")}
        _fresh_sports    = {r.get("sport") for r in fresh_singles_display if r.get("sport")}

        # Sports skipped by a league filter this run — always preserve their morning picks.
        _not_analyzed = {
            entry.label
            for slug, entry in REGISTRY.items()
            if entry.caps.in_main_display_pool and slug not in leagues
        }

        # Preserve: (1) sport not in this run's league filter, OR
        #           (2) sport was analyzed, had games in odds, but produced no display picks
        #               (typically a context-fetch failure).
        _preserve_sports = _not_analyzed | ((_morning_sports & _sports_with_games) - _fresh_sports)
        if _preserve_sports:
            logger.info(
                f"Subsequent run: preserving morning display picks for {_preserve_sports}"
            )
        _preserved_display = [r for r in _morning_display if r.get("sport") in _preserve_sports]

        # Always carry forward locked picks from analyzed sports too — once a game
        # starts, that pick must never disappear from display regardless of fresh output.
        _morning_locked = [
            {**r, "locked": True}
            for r in _morning_display
            if r.get("sport") not in _preserve_sports
            and _game_started(r.get("commence_time", ""))
        ]

        final_singles_display = fresh_singles_display + _preserved_display + _morning_locked

        # Preserve morning game counts for sports whose odds vanish once games start,
        # AND for sports not analyzed on this run (e.g. --league ipl only).
        # The odds API stops listing a game the moment it begins, so a subsequent run
        # sees 0 games even though picks exist — falling back to the morning count keeps
        # the header summary and has_* flags correct.
        # Skips uses_pending_file sports (IPL): their count is managed by the pending
        # section above and already reflected in game_counts["ipl"].
        for _slug in REGISTRY:
            if not REGISTRY[_slug].caps.uses_pending_file and not game_counts.get(_slug, 0):
                game_counts[_slug] = state.get(f"{_slug}_game_count", 0)
        # Sync named variables after the fallback pass.
        nba_game_count  = game_counts.get("nba",  nba_game_count)
        mlb_game_count  = game_counts.get("mlb",  mlb_game_count)
        nfl_game_count  = game_counts.get("nfl",  nfl_game_count)
        nhl_game_count  = game_counts.get("nhl",  nhl_game_count)
        ipl_game_count  = game_counts.get("ipl",  ipl_game_count)
        wnba_game_count = game_counts.get("wnba", wnba_game_count)
        mls_game_count  = game_counts.get("mls",  mls_game_count)
        wc_game_count   = game_counts.get("wc",   wc_game_count)

        # Carry forward locked picks for own-tile sports (WNBA, MLS, any future sport).
        # Reads from write-once morning backup — same pattern as budget singles.
        # Skips IPL: its display is fully managed by the rolling pending section above.
        for _own_slug, _own_entry in REGISTRY.items():
            if _own_entry.caps.in_main_display_pool or _own_entry.caps.uses_pending_file:
                continue
            _morning_own = (
                state.get(f"morning_{_own_slug}_display")
                or state.get(f"{_own_slug}_display", [])
            )
            # Cap the morning backup to MAX_SINGLE_BETS so that state files
            # written before the cap was introduced don't flood the carry-forward.
            _morning_own = _morning_own[:MAX_SINGLE_BETS]
            if not _morning_own:
                continue
            _fresh_own      = fresh_own_displays.setdefault(_own_slug, [])
            _fresh_own_keys = {(r.get("home_team"), r.get("away_team")) for r in _fresh_own}
            for _or in _morning_own:
                if _game_started(_or.get("commence_time", "")):
                    _okey = (_or.get("home_team"), _or.get("away_team"))
                    if _okey not in _fresh_own_keys:
                        _fresh_own.append({**_or, "locked": True})
                        _fresh_own_keys.add(_okey)
                        logger.info(
                            f"{_own_entry.label}: carrying forward locked pick "
                            f"'{_or.get('pick')}' ({_or.get('game')})"
                        )
        # Refresh named aliases after the carry-forward loop.
        fresh_wnba_display = fresh_own_displays.get("wnba", fresh_wnba_display)
        fresh_mls_display  = fresh_own_displays.get("mls",  fresh_mls_display)

        # Props display: preserve morning props for sports not analyzed this run,
        # and any locked props (game already started) from analyzed sports.
        _morning_props_display = state.get("props_display") or []
        _preserved_props = [
            p for p in _morning_props_display
            if p.get("sport") in _not_analyzed
            or _game_started(p.get("commence_time", ""))
        ]
        final_props_display = fresh_props_display + _preserved_props

        # Persist updated state — morning_*_display keys are intentionally NOT
        # updated here; they stay locked to the first run's values all day.
        save_state(today, {
            "date":          today.isoformat(),
            "first_run_at":  state.get("first_run_at"),
            "singles":       final_singles,
            "singles_display": final_singles_display,
            "morning_singles_display": state.get("morning_singles_display"),
            "parlays":       final_parlays,
            "props":         final_props,
            "props_display": final_props_display,
            "warnings":      change_warnings,
            "odds_api_credits": get_api_credits(),
            "ipl_games_analyzed": ipl_games_analyzed if ipl_games_analyzed else state.get("ipl_games_analyzed", 0),
            # Per-sport game counts — falls back to morning state for sports not
            # analyzed this run (e.g. filtered out by --league).
            **{f"{_s}_game_count": game_counts.get(_s, state.get(f"{_s}_game_count", 0))
               for _s in REGISTRY},
            # Own-tile display picks — falls back to morning state for unanalyzed sports.
            # Always capped at MAX_SINGLE_BETS so stale oversized states are corrected.
            **{f"{_s}_display": (fresh_own_displays.get(_s, state.get(f"{_s}_display", [])))[:MAX_SINGLE_BETS]
               for _s in REGISTRY if not REGISTRY[_s].caps.in_main_display_pool},
            # Morning backups — intentionally NOT updated; stay locked to first-run values.
            **{f"morning_{_s}_display": state.get(f"morning_{_s}_display")
               for _s in REGISTRY
               if not REGISTRY[_s].caps.in_main_display_pool
               and not REGISTRY[_s].caps.uses_pending_file},
        })

        if change_warnings:
            logger.warning(f"{len(change_warnings)} pick change(s) since morning run")
            for w in change_warnings:
                logger.warning(f"  {w.get('reason', w)}")

    # Hydrate narrative/context for any state-loaded picks missing those keys
    # (also catches WNBA/IPL picks saved before those sports had narrative support)
    final_singles_display = [_hydrate_bet(d) for d in final_singles_display]
    final_singles         = [_hydrate_bet(d) for d in final_singles]
    # ── FINAL exposure gate ─────────────────────────────────────────────────
    # The one chokepoint that sees exactly what reaches the money card, after
    # merge_picks() has mixed fresh picks with locked morning ones. Idempotent,
    # so this is a no-op whenever the "fresh" pass above already bounded the day.
    _cap_daily_exposure_safe(final_singles, final_parlays, label="final")
    final_props_display   = [_hydrate_prop(d) for d in final_props_display]
    final_props           = [_hydrate_prop(d) for d in final_props]
    # Hydrate all own-tile sports in one pass, then refresh named aliases.
    fresh_own_displays = {
        _s: [_hydrate_bet(d) for d in _disp]
        for _s, _disp in fresh_own_displays.items()
    }
    fresh_ipl_display  = fresh_own_displays.get("ipl",  fresh_ipl_display)
    fresh_wnba_display = fresh_own_displays.get("wnba", fresh_wnba_display)
    fresh_mls_display  = fresh_own_displays.get("mls",  fresh_mls_display)

    # ------------------------------------------------------------------ #
    #  Build report & render HTML
    # ------------------------------------------------------------------ #
    report_data = build_report(
        run_date=today,
        singles=final_singles,
        singles_display=final_singles_display,
        parlays=final_parlays,
        props=final_props,
        props_display=final_props_display,
        nba_game_count=nba_game_count,
        mlb_game_count=mlb_game_count,
        nfl_game_count=nfl_game_count,
        nhl_game_count=nhl_game_count,
        ipl_game_count=ipl_game_count,
        ipl_games_analyzed=ipl_games_analyzed,
        ipl_display=fresh_ipl_display,
        wnba_game_count=wnba_game_count,
        wnba_display=fresh_wnba_display,
        mls_display=fresh_mls_display,
        mls_game_count=mls_game_count,
        wc_display=fresh_wc_display,
        wc_game_count=wc_game_count,
        ligamx_display=fresh_ligamx_display,
        ligamx_game_count=ligamx_game_count,
        cfb_display=fresh_cfb_display,
        cfb_game_count=cfb_game_count,
        errors=errors,
        change_warnings=change_warnings,
        odds_api_credits=get_api_credits(),
        fresh_odds=True,   # full run always fetches live odds
    )

    template_dir = Path(__file__).parent / "report" / "templates"
    env          = Environment(loader=FileSystemLoader(str(template_dir)))

    # Classic report
    template     = env.get_template("report.html")
    html         = template.render(report=report_data)

    out_dir  = Path(REPORT_DIR)
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / REPORT_FILE
    out_path.write_text(html, encoding="utf-8")
    logger.info(f"Report written to {out_path}")

    # SPA report
    try:
        spa_template = env.get_template("report_spa.html")
        spa_html     = spa_template.render(report=report_data)
        spa_path     = out_dir / "index_spa.html"
        spa_path.write_text(spa_html, encoding="utf-8")
        logger.info(f"SPA report written to {spa_path}")
    except Exception as e:
        logger.warning(f"SPA render skipped: {e}")

    _write_sw(out_dir, today)
    bet_count = len(report_data["all_singles"]) + len(final_parlays)
    if send_email:
        send_report(html, today, bet_count)

    return bet_count


def main():
    parser = argparse.ArgumentParser(description="Sports Betting Analysis System")
    parser.add_argument("--league", choices=["nba", "mlb", "nfl", "nhl", "ipl", "wnba", "mls", "wc"], help="Run for one league only")
    parser.add_argument("--no-email", action="store_true", help="Skip email delivery")
    parser.add_argument("--reevaluate", action="store_true",
                        help="Re-evaluate unlocked picks and replace any no longer in the top options")
    parser.add_argument("--code-only", action="store_true",
                        help="Re-render report from saved state — zero Odds API calls (for visual/template deploys)")
    args = parser.parse_args()

    # Default = every registered sport. Derived from REGISTRY so adding a new
    # sport can never silently miss the daily run again (WC was skipped on its
    # opening day, June 11 2026, because this list was hardcoded without it).
    # Out-of-season sports are filtered inside run() via caps.active_months.
    leagues   = [args.league] if args.league else list(REGISTRY.keys())
    bet_count = run(leagues=leagues, send_email=not args.no_email,
                    reevaluate=args.reevaluate, code_only=args.code_only)
    logger.info(f"Done. {bet_count} bet recommendation(s) generated.")
    sys.exit(0)


if __name__ == "__main__":
    main()
