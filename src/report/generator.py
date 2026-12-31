"""Assembles pre-serialised pick dicts into the report context for Jinja templating."""
import json
import logging
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Optional
from src.config import (BUDGET_MIN_EDGE, DAILY_BUDGET, MAX_SINGLE_BETS,
                        PWA_HIDDEN_MARKETS, PWA_MODEL_PROB_FLOOR)


def _pwa_show(d: dict) -> bool:
    """Render-layer display gate (mirrors main.py `_pwa_display_eligible`, dict form).

    Hides totals/draws + sub-floor longshots from the cards. Applied here too so
    the gate holds on code-only re-renders of already-saved state, not only on
    fresh analysis. Never affects the shadow/decision logs. Fail-open.
    """
    try:
        if (d.get("bet_type") or "") in PWA_HIDDEN_MARKETS:
            return False
        mp = d.get("model_prob")
        if mp is None and d.get("model_prob_pct") is not None:
            mp = float(d["model_prob_pct"]) / 100.0
        if mp is not None and float(mp) < PWA_MODEL_PROB_FLOOR:
            return False
        return True
    except Exception:
        return True

logger = logging.getLogger(__name__)


#: Graded props with a recorded price needed before the verdict tile stops
#: saying "collecting". 50 is the project's standing number for a CLV-class
#: verdict per market, and it is the same order of magnitude needed here.
PROP_MARKET_MIN_N = 50


def _load_prop_market_panel() -> Dict:
    """Did the hit-rate method beat the PRICE? The experiment's scoreboard.

    ⚠️ This is a different question from the existing "Props Model Accuracy"
    panel, which measures projection error against the actual stat. A 55% hit
    rate is a LOSS at 60c and a WIN at 45c, so accuracy alone cannot say
    whether the method makes money. This panel compares the realised win rate
    against the mean price actually paid.

    ⚠️ It will read "collecting" for a while, and that is the honest state:
    1,423 props were graded between Apr and Nov 2026 and NOT ONE stored the
    price, so none of that history can be scored. There is no backfill — a
    prop feature only has history from the day it was written down (Dec 1
    2026 here). Rendering a number from the price-less rows would be
    inventing one.
    """
    import json as _json
    import math as _math
    from pathlib import Path as _Path

    out = {"has_data": False, "n": 0, "min_n": PROP_MARKET_MIN_N,
           "win_rate": None, "mean_price": None, "edge_pp": None,
           "z": None, "by_sport": [], "graded_total": 0, "priced_total": 0,
           "hist": {"n": 0, "wins": 0, "sum_price": 0.0}, "hist_by_sport": {}}
    try:
        fp = _Path("state/prop_history.json")
        if not fp.exists():
            return out
        rows = _json.loads(fp.read_text())
        if not isinstance(rows, list):
            return out
    except Exception:
        return out

    graded = [r for r in rows if isinstance(r, dict) and isinstance(r.get("hit"), bool)]
    out["graded_total"] = len(graded)
    priced = [r for r in graded
              if isinstance(r.get("price"), (int, float)) and 0 < r["price"] < 1]
    out["priced_total"] = len(priced)
    if not priced:
        return out

    def _stats(rs):
        n = len(rs)
        wins = sum(1 for r in rs if r.get("hit") is True)
        wr = wins / n
        mp = sum(float(r["price"]) for r in rs) / n
        edge = wr - mp
        # Binomial s.e. of the win rate under the market's own mean price —
        # the same framing the outcome governor uses for games.
        se = _math.sqrt(max(mp * (1.0 - mp), 1e-9) / n)
        return {"n": n, "wins": wins,
                "win_rate": round(wr * 100, 1),
                "mean_price": round(mp * 100, 1),
                "edge_pp": round(edge * 100, 2),
                "z": round(edge / se, 2) if se > 0 else None}

    agg = _stats(priced)
    out.update({k: agg[k] for k in ("n", "win_rate", "mean_price", "edge_pp", "z")})

    # Before-today baseline for the live updater in the PWA, which adds each
    # prop as its game goes final. Same rule as load_prop_accuracy: anything
    # already in history for today is excluded so it is never counted twice.
    from datetime import datetime as _dt, timezone as _tz, timedelta as _tdl
    _now = _dt.now(_tz.utc)
    _today = (_now + _tdl(hours=-7 if 3 <= _now.month <= 10 else -8)).date().isoformat()
    _hist = [r for r in priced if str(r.get("date", "")) < _today]
    out["hist"] = {"n": len(_hist),
                   "wins": sum(1 for r in _hist if r.get("hit") is True),
                   "sum_price": round(sum(float(r["price"]) for r in _hist), 4)}
    out["hist_by_sport"] = {}
    for r in _hist:
        d = out["hist_by_sport"].setdefault(r.get("sport") or "?",
                                            {"n": 0, "wins": 0, "sum_price": 0.0})
        d["n"] += 1
        d["wins"] += 1 if r.get("hit") is True else 0
        d["sum_price"] = round(d["sum_price"] + float(r["price"]), 4)
    out["has_data"] = agg["n"] >= PROP_MARKET_MIN_N

    by_sport = {}
    for r in priced:
        by_sport.setdefault(r.get("sport") or "?", []).append(r)
    out["by_sport"] = sorted(
        ({"sport": sp, **_stats(rs)} for sp, rs in by_sport.items()),
        key=lambda d: -d["n"])
    return out


def _load_clv_panel() -> Dict:
    """
    Load the persisted CLV governor state (state/clv_state.json) and shape it
    for the template. CLV = closing-line value: market_prob_at_close minus
    market_prob at pick time. Positive = the market moved toward our picks.
    """
    out = {"has_data": False, "computed_at": None, "markets": [], "thresholds": {}}
    path = Path("state/clv_state.json")
    if not path.exists():
        return out
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as e:
        logger.debug(f"CLV panel load failed (non-fatal): {e}")
        return out

    out["computed_at"] = data.get("computed_at")
    out["thresholds"]  = data.get("thresholds", {})
    p1 = out["thresholds"].get("phase1_min_n", 30)
    p2 = out["thresholds"].get("phase2_min_n", 50)

    for m in data.get("markets", []) or []:
        n       = int(m.get("n", 0))
        avg_clv = float(m.get("avg_clv", 0.0))
        phase   = int(m.get("phase", 0))
        gated   = bool(m.get("gated", False))
        avg_pct = avg_clv * 100

        if gated:
            status_label, status_class = "GATED — excluded from budget", "status-gated"
        elif phase == 0:
            status_label = f"Observing — {max(0, p1 - n)} graded picks to activation"
            status_class = "status-building"
        elif phase == 1:
            status_label = f"Active (extreme gate only) — {max(0, p2 - n)} picks to full gate"
            status_class = "status-active"
        else:
            status_label, status_class = "Active — full gate", "status-active"

        out["markets"].append({
            "sport":        m.get("sport", ""),
            "market_type":  m.get("market_type", ""),
            "n":            n,
            "avg_clv_pct":  round(avg_pct, 2),
            "clv_display":  f"{avg_pct:+.2f}%",
            "phase":        phase,
            "gated":        gated,
            "status_label": status_label,
            "status_class": status_class,
        })

    # Sort: gated first (most important), then by sample size descending
    out["markets"].sort(key=lambda r: (not r["gated"], -r["n"]))
    out["has_data"] = bool(out["markets"])
    return out


def _load_calibration_panel() -> Dict:
    """
    Load the persisted calibration state and shape it for the template.

    Returns a dict with:
        has_data:        bool — True if state file exists and has any markets
        computed_at:     ISO timestamp
        markets:         list of per-(sport, market_type) entries with display-friendly fields
        phase_counts:    {"0": N, "A": N, "B": N, "C": N}
        thresholds:      phase sample-size thresholds (for "next milestone" labels)
    """
    out = {
        "has_data":     False,
        "computed_at":  None,
        "markets":      [],
        "phase_counts": {"0": 0, "A": 0, "B": 0, "C": 0},
        "thresholds":   {},
    }
    path = Path("state/calibration_state.json")
    if not path.exists():
        return out
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as e:
        logger.debug(f"Calibration panel load failed (non-fatal): {e}")
        return out

    out["computed_at"] = data.get("computed_at")
    out["thresholds"]  = data.get("phase_thresholds", {})

    markets = data.get("markets", []) or []
    phase_a_min = out["thresholds"].get("phase_a_min", 100)
    phase_b_min = out["thresholds"].get("phase_b_min", 400)

    for m in markets:
        phase     = m.get("phase", "0")
        n_settled = int(m.get("n_settled", 0))
        n_total   = int(m.get("n_total", n_settled))
        single_ratio = float(m.get("single_ratio", 1.0))
        # "Applied" = what edges are multiplied by right now. In Phase 0 this is
        # the target shrunk by sample-size credibility; in Phase A+ it equals the
        # target. Fall back to recomputing it if an older state file lacks the
        # field, so the panel works before the next calibration run rewrites state.
        if "applied_ratio" in m:
            applied_ratio = float(m["applied_ratio"])
        elif phase == "0":
            cred = min(1.0, n_settled / phase_a_min) if phase_a_min else 0.0
            applied_ratio = 1.0 + (single_ratio - 1.0) * cred
        else:
            applied_ratio = single_ratio

        # Status label and progress toward next phase
        if phase == "0":
            next_milestone = f"{max(0, phase_a_min - n_settled)} settled picks to Phase A"
            status_label   = "Building data"
            status_class   = "status-building"
        elif phase == "A":
            next_milestone = f"{max(0, phase_b_min - n_settled)} settled picks to Phase B (buckets)"
            status_label   = "Phase A — single ratio active"
            status_class   = "status-active"
        elif phase == "B":
            next_milestone = "Phase B — per-bucket calibration active"
            status_label   = "Phase B — bucket calibration"
            status_class   = "status-active-b"
        elif phase == "C":
            next_milestone = "Phase C — isotonic curve active"
            status_label   = "Phase C — isotonic"
            status_class   = "status-active-c"
        else:
            next_milestone = ""
            status_label   = phase
            status_class   = ""

        # Target = the full measured correction (realized ÷ predicted).
        # Applied = what's multiplying edges right now (ramps toward target as
        # data accumulates). They're equal in Phase A+; in Phase 0 applied is a
        # credibility-weighted fraction of target.
        ratio_pct_drift   = (single_ratio - 1.0) * 100
        applied_pct_drift = (applied_ratio - 1.0) * 100
        # Only show a numeric target once there's enough data to be meaningful.
        if n_settled > 0:
            ratio_display   = f"{single_ratio:.3f} ({ratio_pct_drift:+.1f}%)"
            applied_display = f"{applied_ratio:.3f} ({applied_pct_drift:+.1f}%)"
        else:
            ratio_display   = "—"
            applied_display = "1.000 (+0.0%)"

        out["phase_counts"][phase] = out["phase_counts"].get(phase, 0) + 1
        out["markets"].append({
            "sport":          m.get("sport", ""),
            "market_type":    m.get("market_type", ""),
            "phase":          phase,
            "n_total":        n_total,
            "n_settled":      n_settled,
            "single_ratio":   single_ratio,
            "ratio_display":  ratio_display,
            "ratio_drift_pct": ratio_pct_drift,
            "applied_ratio":   applied_ratio,
            "applied_display": applied_display,
            "applied_drift_pct": applied_pct_drift,
            "predicted_rate_pct": round(float(m.get("single_predicted_rate", 0)) * 100, 1) if n_settled > 0 else None,
            "realized_rate_pct":  round(float(m.get("single_realized_rate",  0)) * 100, 1) if n_settled > 0 else None,
            "status_label":   status_label,
            "status_class":   status_class,
            "next_milestone": next_milestone,
            "buckets":        m.get("buckets", []),
        })

    # Sort: active phases first (more interesting), then by sport / market
    phase_order = {"C": 0, "B": 1, "A": 2, "0": 3}
    out["markets"].sort(key=lambda m: (
        phase_order.get(m["phase"], 9),
        m["sport"],
        m["market_type"],
    ))

    out["has_data"] = bool(out["markets"])
    return out


def _now_pacific_str() -> str:
    now_utc = datetime.now(timezone.utc)
    offset = -7 if 3 <= now_utc.month <= 10 else -8
    label = "PDT" if offset == -7 else "PST"
    pacific = now_utc + timedelta(hours=offset)
    return pacific.strftime(f"%B %d, %Y at %I:%M %p {label}")


def _load_alt_lines(run_date: date) -> Dict[str, List[Dict]]:
    """Today's shown alternate lines by sport label, from state/alt_log/.

    Read from the log rather than threaded through the picks state, so a
    code-only redeploy renders the same alternate lines the morning run chose.
    Never raises: an unreadable log only hides the section.
    """
    try:
        from src.state.alt_log import shown_for
        out: Dict[str, List[Dict]] = {}
        for r in shown_for(run_date):
            out.setdefault(str(r.get("sport") or "").upper(), []).append(r)
        return out
    except Exception:
        return {}


def build_report(
    run_date: date,
    singles: List[Dict],          # budget-qualifying picks (edge >= MIN_EDGE), for allocation table
    parlays: List[Dict],
    props: List[Dict],
    nba_game_count: int,
    mlb_game_count: int,
    errors: List[str],
    change_warnings: Optional[List[Dict]] = None,
    odds_api_credits: Optional[Dict] = None,
    nfl_game_count: int = 0,
    nhl_game_count: int = 0,
    ipl_game_count: int = 0,
    ipl_games_analyzed: int = 0,                    # raw Odds API game count (before pending override)
    ipl_display: Optional[List[Dict]] = None,       # all positive-EV IPL picks (watchlist only)
    singles_display: Optional[List[Dict]] = None,   # all positive-EV picks for league section display
    props_display: Optional[List[Dict]] = None,     # all positive-EV props for league section display
    wnba_game_count: int = 0,
    wnba_display: Optional[List[Dict]] = None,
    mls_display: Optional[List[Dict]] = None,
    mls_game_count: int = 0,
    wc_display: Optional[List[Dict]] = None,
    wc_game_count: int = 0,
    ligamx_display: Optional[List[Dict]] = None,
    ligamx_game_count: int = 0,
    cfb_display: Optional[List[Dict]] = None,
    cfb_game_count: int = 0,
    fresh_odds: bool = False,   # True only when a full odds-fetch run generated this report
) -> Dict:
    change_warnings = change_warnings or []

    # Display pool: use singles_display (all positive-EV picks) if provided and non-empty,
    # otherwise fall back to singles (budget-qualifying only).
    # NOTE: an empty list means the new code hasn't run yet (old state) or no games today;
    # in both cases falling back to singles is the right thing to do.
    _display = singles_display if singles_display else singles

    # NHL graduated to a budget sport (June 2026) — it now competes for the
    # top-5 budget slots alongside NBA/MLB/NFL (handled below via the shared
    # _top_singles_for_sport + _tag_alloc path). No separate watchlist routing.

    # IPL is watchlist-only — never enters budget allocation or parlays.
    def _wl_sort_key(r):
        return (0 if r.get("confidence") == "HIGH" else 1,
                -r.get("edge", 0),
                -r.get("model_prob_pct", 0))

    ipl_watchlist = sorted(
        [s for s in (ipl_display or []) if _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    # WNBA is watchlist-only — never enters budget allocation or parlays.
    wnba_watchlist = sorted(
        [s for s in (wnba_display or []) if s.get("sport") == "WNBA" and _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    # MLS is watchlist-only — never enters budget allocation or parlays.
    mls_watchlist = sorted(
        [s for s in (mls_display or []) if s.get("sport") == "MLS" and _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    # World Cup is watchlist-only — never enters budget allocation or parlays.
    ligamx_watchlist = sorted(
        [s for s in (ligamx_display or []) if s.get("sport") == "LIGAMX" and _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    wc_watchlist = sorted(
        [s for s in (wc_display or []) if s.get("sport") == "WC" and _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    # College football — watchlist only, its own tile.
    cfb_watchlist = sorted(
        [s for s in (cfb_display or []) if s.get("sport") == "CFB" and _pwa_show(s)],
        key=_wl_sort_key,
    )[:MAX_SINGLE_BETS]

    # Decorate settled NHL / WNBA / MLS watchlist cards with status='settled'
    # and result='WON'/'LOST' so the HTML template can stamp data-in-history="1"
    # on them.  Without this flag the JS updateWatchlistTiles() would count them
    # again on top of the data-hist-won/lost baseline that the morning run already
    # wrote (double-count).  IPL is handled separately via watchlist_pending.json.
    try:
        from src.data.outcome_checker import _load_watchlist_history
        from datetime import datetime as _dt
        _wl_hist = _load_watchlist_history()
        # Build lookup: (sport, pick, game, date) → result
        _wl_settled: Dict = {}
        for _r in _wl_hist:
            if _r.get("result") in ("WON", "LOST"):
                _wl_settled[(_r["sport"], _r["pick"], _r["game"], _r["date"])] = _r["result"]

        def _card_date(card: Dict) -> str:
            ct = card.get("commence_time", "")
            if ct:
                try:
                    return _dt.fromisoformat(ct.replace("Z", "+00:00")).date().isoformat()
                except Exception:
                    pass
            return ""

        def _mark_settled(cards: List[Dict], sport: str) -> List[Dict]:
            out = []
            for c in cards:
                key = (sport, c.get("pick", ""), c.get("game", ""), _card_date(c))
                result = _wl_settled.get(key)
                if result:
                    c = {**c, "status": "settled", "result": result}
                out.append(c)
            return out

        wnba_watchlist = _mark_settled(wnba_watchlist, "WNBA")
        mls_watchlist  = _mark_settled(mls_watchlist,  "MLS")
        wc_watchlist   = _mark_settled(wc_watchlist,   "WC")
        ligamx_watchlist = _mark_settled(ligamx_watchlist, "LIGAMX")
        ipl_watchlist  = _mark_settled(ipl_watchlist,  "IPL")
    except Exception as _e:
        logger.debug(f"Watchlist settled decoration skipped: {_e}")

    # Top picks: HIGH confidence first, then by edge within each tier.
    # Deduplicate by (sport, home_team, away_team, bet_type) — a line move creates
    # a new pick label but it's the same bet; keep the first (highest-edge) occurrence.
    _seen_game_bets: set = set()
    _deduped_pool = []
    for s in sorted(
        [s for s in singles if _pwa_show(s)],
        key=lambda r: (0 if r["confidence"] == "HIGH" else 1,
                       -(r.get("effective_edge") or r["edge"]),
                       -(r.get("model_prob_raw") or r.get("model_prob_pct", 50) / 100)),
    ):
        _key = (s.get("sport", ""), s.get("home_team", ""), s.get("away_team", ""), s.get("bet_type", ""))
        if _key not in _seen_game_bets:
            _seen_game_bets.add(_key)
            _deduped_pool.append(s)
    all_singles = _deduped_pool[:MAX_SINGLE_BETS]
    nba_singles = [s for s in all_singles if s["sport"] == "NBA"]
    mlb_singles = [s for s in all_singles if s["sport"] == "MLB"]
    nfl_singles = [s for s in all_singles if s["sport"] == "NFL"]
    nhl_singles = [s for s in all_singles if s["sport"] == "NHL"]

    # ── Per-league top-5 singles for display in league sections ─────────────
    def _top_singles_for_sport(sport: str) -> List[Dict]:
        """Sort by edge, deduplicate by game+bet_type, cap at MAX_SINGLE_BETS.
        Locked budget picks (game has started) are always included first so they
        remain visible even after the Odds API stops returning their game."""
        seen: set = set()
        out = []
        # 1. Locked budget picks go first — they must always show in their section.
        locked_budget = sorted(
            [s for s in singles if s.get("sport") == sport and s.get("locked") and _pwa_show(s)],
            key=lambda r: (-r.get("effective_edge", r["edge"]),
                           -(r.get("model_prob_raw") or r.get("model_prob_pct", 50) / 100)),
        )
        for s in locked_budget:
            k = (s.get("home_team", ""), s.get("away_team", ""), s.get("bet_type", ""))
            if k not in seen:
                seen.add(k)
                out.append(s)
        # 2. Fill with display pool (sorted by confidence + effective edge).
        # Uses effective_edge (calibration-adjusted) for consistency with slot selection —
        # a MEDIUM MLB ML at 15% raw edge is only ~13% effective (MLB ratio ≈ 0.87).
        #
        # Locked budget pins DON'T count against the display cap (Jul 10 2026):
        # since BUDGET_MIN_EDGE (5%) diverged the budget from the display top-5,
        # counting pins against the cap let 5 locked budget picks evict every
        # display-only pick on evening re-renders — the promoted-but-sub-floor
        # Padres pick vanished from the MLB tab mid-game. The tab is now the
        # UNION of (top MAX_SINGLE_BETS display picks) + (locked budget picks):
        # identical to before on days the lists coincide, and never evicts a
        # top-5 display pick when they diverge.
        _rank = 0
        for s in sorted(
            [s for s in _display if s.get("sport") == sport and _pwa_show(s)
             and not str(s.get("bet_type", "")).startswith("F5 ")],
            key=lambda r: (0 if r["confidence"] == "HIGH" else 1,
                           -r.get("effective_edge", r["edge"]),
                           -(r.get("model_prob_raw") or r.get("model_prob_pct", 50) / 100)),
        ):
            _rank += 1
            if _rank > MAX_SINGLE_BETS:
                break
            k = (s.get("home_team", ""), s.get("away_team", ""), s.get("bet_type", ""))
            if k not in seen:
                seen.add(k)
                out.append(s)
        # Final display order: confidence-first, then effective edge. Step 1 pins
        # locked (game-started) picks first ONLY to guarantee they keep a slot
        # (the odds API drops started games); without this re-sort a locked MEDIUM
        # would jump ahead of a HIGH-confidence pick once games begin — which is
        # exactly what made the evening MLB tab look mis-sorted vs the morning one.
        out.sort(key=lambda r: (0 if r.get("confidence") == "HIGH" else 1,
                                -r.get("effective_edge", r["edge"]),
                                -(r.get("model_prob_raw") or r.get("model_prob_pct", 50) / 100)))
        return out

    # First-5-innings picks get their OWN section in the MLB tab (watchlist-only,
    # never Today's Card). Kept out of the main MLB singles list above so they
    # compete with each other, not with full-game picks.
    mlb_f5_singles = sorted(
        [s for s in _display
         if s.get("sport") == "MLB" and str(s.get("bet_type", "")).startswith("F5 ")
         and _pwa_show(s)],
        key=lambda r: (0 if r.get("confidence") == "HIGH" else 1,
                       -r.get("effective_edge", r.get("edge", 0)),
                       -(r.get("model_prob_raw") or r.get("model_prob_pct", 50) / 100)),
    )[:MAX_SINGLE_BETS]

    nba_top_singles_raw = _top_singles_for_sport("NBA")
    mlb_top_singles_raw = _top_singles_for_sport("MLB")
    nfl_top_singles_raw = _top_singles_for_sport("NFL")
    nhl_top_singles_raw = _top_singles_for_sport("NHL")   # NHL graduated to budget (Jun 2026)

    # Tag which singles are in the budget allocation pool (rank 1-5).
    # Also override cost/profit/contracts with the allocation pool's locked values so
    # the bet card data-attributes always match what the allocation table displays.
    # Without this, a subsequent run that refreshes odds can silently change the card
    # data-cost/data-profit while the allocation table retains morning-run pricing,
    # causing the live "Today's Profit" JS calculation to diverge from what the user sees.
    _alloc_rank_map = {(r["pick"], r["game"]): i for i, r in enumerate(all_singles, 1)}
    _alloc_data_map = {(r["pick"], r["game"]): r for r in all_singles}

    def _gated_markets():
        """{(SPORT, market_type)} currently gated out of the budget.

        Read from the governors' own snapshots rather than re-derived, so the
        explanation on a card cannot drift from the decision that produced it.
        """
        out = set()
        for name in ("clv_state.json", "outcome_state.json"):
            try:
                path = Path("state") / name
                if not path.exists():
                    continue
                with open(path) as f:
                    data = json.load(f)
                for m in data.get("markets") or []:
                    if m.get("gated"):
                        out.add(((m.get("sport") or "").upper(),
                                 m.get("market_type") or ""))
            except Exception:
                continue
        return out

    _GATED = _gated_markets()

    def _not_on_card_reason(rec):
        """Why this pick is not on the money card.

        ⚠️ DERIVED HERE, not required from the run. `budget_block` is stamped at
        routing time and is preferred when present, but a report re-rendered
        from saved state (every --code-only render, and every state file
        written before that field existed) would otherwise fall through to a
        guess. Guessing was worse than saying nothing: the first version of
        this reported "one bet per game" for a CLV-gated spread, which reads as
        "it lost a fair race" when in fact the system refused to bet it.

        Order matters. The "cannot" and "refused" reasons are checked before
        the slot race, because a pick that was never eligible did not lose one.
        """
        blk = rec.get("budget_block")
        if blk:
            return blk
        sport = (rec.get("sport") or "").upper()
        market = rec.get("bet_type") or ""
        if (sport, market) in _GATED:
            return (f"{sport} {market} is gated out of real money on its own "
                    f"track record — display only")
        if (rec.get("num_contracts") or 0) <= 0:
            return "stake rounds to under one contract at the current bankroll"
        eff = rec.get("effective_edge", rec.get("edge") or 0)
        if eff < BUDGET_MIN_EDGE:
            return (f"effective edge {eff * 100:.1f}% is under the "
                    f"{BUDGET_MIN_EDGE * 100:.0f}% real-money floor")
        for key in _alloc_rank_map:
            if key[1] == rec.get("game") and key[0] != rec.get("pick"):
                return f"one bet per game — this game's slot went to {key[0]}"
        if _alloc_rank_map:
            return "outside the top slots by effective edge"
        return None

    def _tag_alloc(lst):
        out = []
        for rec in lst:
            key = (rec["pick"], rec["game"])
            rank = _alloc_rank_map.get(key)
            if rank is not None:
                # Snap cost/profit/contract fields to the locked allocation values
                alloc = _alloc_data_map[key]
                rec = {
                    **rec,
                    "alloc_rank":           rank,
                    "total_cost":           alloc["total_cost"],
                    "profit_if_win":        alloc["profit_if_win"],
                    "loss_if_lose":         alloc.get("loss_if_lose", alloc["total_cost"]),
                    "num_contracts":        alloc["num_contracts"],
                    "contract_price_cents": alloc.get("contract_price_cents",
                                                      rec.get("contract_price_cents", 0)),
                    "edge_pct":             alloc["edge_pct"],
                    "model_prob_pct":       alloc.get("model_prob_pct", rec.get("model_prob_pct", 50)),
                    "market_prob_pct":      alloc.get("market_prob_pct", rec.get("market_prob_pct", 50)),
                }
            else:
                # ⚠️ Not on the card — say why, or the tab silently disagrees
                # with the card. `budget_block` is stamped at routing time for
                # the "refused"/"cannot" reasons (gated market, stake rounds to
                # zero, under the real-money floor). Everything else lost a
                # slot race, which is decided against the whole slate and so is
                # only knowable here.
                rec = {**rec, "alloc_rank": None,
                       "not_on_card": _not_on_card_reason(rec)}
            out.append(rec)
        return out

    nba_top_singles = _tag_alloc(nba_top_singles_raw)
    mlb_top_singles = _tag_alloc(mlb_top_singles_raw)
    nfl_top_singles = _tag_alloc(nfl_top_singles_raw)
    nhl_top_singles = _tag_alloc(nhl_top_singles_raw)

    # ── Per-league top-6 props for display ───────────────────────────────────
    # Locked props (from the curated `props` list) are always shown first so
    # that settled/in-progress picks never disappear from the display after a
    # subsequent run adds higher-ranked fresh picks to props_display.
    from src.config import MAX_PROPS_PER_SPORT
    _props_pool = props_display if props_display else props
    # Badge recomputed at render (Dec 7 2026) so a rule change shows on the
    # saved card too. Hit-rate props only (they carry hit_count); one rule,
    # defined in prop_hit_rate._card_confidence.
    try:
        from src.models.prop_hit_rate import _card_confidence
        for _p in list(_props_pool) + list(props or []):
            if isinstance(_p, dict) and _p.get("hit_count") is not None:
                _p["confidence"] = _card_confidence(_p)
    except Exception:
        pass
    _locked_prop_keys = {
        f"{p.get('player')}|{p.get('prop_type')}"
        for p in props
        if p.get("locked")
    }

    def _build_sport_props(sport: str) -> list:
        from src.models.prop_hit_rate import rank_key as _prop_rank
        locked = [p for p in props if p.get("sport") == sport and p.get("locked")]
        remaining = MAX_PROPS_PER_SPORT - len(locked)
        if remaining <= 0:
            # ⚠️ Sorted here too. This branch returned the saved list's order
            # unsorted, so the moment every prop of a sport locked at tip-off
            # the card re-shuffled (Dec 2 2026: Towns/Wiggins, ranked #1/#2,
            # dropped to 3rd/4th). The page must never reorder the selector.
            _shown = sorted(locked, key=_prop_rank, reverse=True)[:MAX_PROPS_PER_SPORT]
            try:
                from src.models.prop_hit_rate import same_game_notes
                _shown = [dict(p) for p in _shown]
                same_game_notes(_shown, sport)
            except Exception:
                pass
            return _shown
        # ⚠️ ONE ordering for props: prop_hit_rate.rank_key ("add one miss"
        # probability, then growth). This used to sort HIGH/MEDIUM then edge —
        # a projection-model leftover that silently reordered the card the
        # selector had ranked (Dec 2 2026: a MEDIUM label sent the #2 pick to
        # the bottom). Locked props are ranked by the same key, not pinned on top.
        from src.models.prop_hit_rate import rank_key as _prop_rank
        fresh = sorted(
            [p for p in _props_pool
             if p.get("sport") == sport
             and f"{p.get('player')}|{p.get('prop_type')}" not in _locked_prop_keys],
            key=_prop_rank, reverse=True,
        )[:remaining]
        _shown = sorted(locked + fresh, key=_prop_rank, reverse=True)
        try:
            from src.models.prop_hit_rate import same_game_notes
            _shown = [dict(p) for p in _shown]
            same_game_notes(_shown, sport)
        except Exception:
            pass
        return _shown

    # ⚠️ DERIVED from the registry, not a hand-written list of sports with
    # props. A literal tuple here is the exact shape that has broken five
    # surfaces in one week before: a sport whose props are computed but never
    # displayed looks identical to a sport with no props.
    try:
        from src.sports.registry import REGISTRY as _REG
        _PROP_SPORTS = [e.label for e in _REG.values() if e.caps.has_props]
    except Exception:
        _PROP_SPORTS = ["NBA", "MLB"]
    _props_by_sport = {sp: _build_sport_props(sp) for sp in _PROP_SPORTS}
    # Rank shown on each card ("#1"), so the bet stays identifiable however the
    # page is laid out. Copies, so the saved state is never mutated.
    _props_by_sport = {
        sp: [{**p, "display_rank": i + 1} for i, p in enumerate(lst)]
        for sp, lst in _props_by_sport.items()
    }
    nba_props_display = _props_by_sport.get("NBA", [])
    mlb_props_display = _props_by_sport.get("MLB", [])
    nfl_props_display = _props_by_sport.get("NFL", [])
    nhl_props_display = _props_by_sport.get("NHL", [])

    total_allocated  = sum(r["total_cost"] for r in all_singles)
    parlay_allocated = sum(p["total_cost"] for p in parlays)
    grand_total      = total_allocated + parlay_allocated
    try:
        from src.state.bankroll import load_bankroll as _load_br
        _current_bankroll = _load_br()
    except Exception:
        _current_bankroll = DAILY_BUDGET
    reserve          = max(0.0, _current_bankroll - grand_total)

    # ── Allocation table rows ────────────────────────────────────────────────
    allocation_rows = []
    for i, rec in enumerate(all_singles, 1):
        allocation_rows.append({
            "rank":          i,
            "label":         f"{rec['pick']}" + (" (ML)" if rec['bet_type'] == "Moneyline" else ""),
            "game":          rec["game"],
            "game_time":     rec.get("game_time", ""),
            "sport":         rec["sport"],
            "home_team":     rec.get("home_team", ""),
            "away_team":     rec.get("away_team", ""),
            "edge_pct":      rec["edge_pct"],
            "contracts":     rec["num_contracts"],
            "cost":          rec["total_cost"],
            "profit_if_win": rec["profit_if_win"],
            "pct_of_budget": round(rec["total_cost"] / _current_bankroll * 100, 1),
            "confidence":    rec.get("kelly_fraction", 0),
            "locked":        rec.get("locked", False),
            "commence_time": rec.get("commence_time", ""),
            # Needed by JS for win-prob / WON-LOST
            "market_prob_pct": rec.get("market_prob_pct", 50),
            "bet_type":      rec["bet_type"],
            "game_note":     rec.get("game_note", "") or "",
            "pick":          rec["pick"],
            "contract_price_cents": rec.get("contract_price_cents", 0),
            "loss_if_lose":         rec.get("loss_if_lose", rec.get("total_cost", 0)),
            "expected_value":       rec.get("expected_value", 0),
            "conf_label":           rec.get("confidence", "MEDIUM"),
        })

    for j, par in enumerate(parlays, 1):
        # Build a compact legs JSON for live win-prob in the allocation table
        legs_json = json.dumps([{
            "home_team":      l.get("home_team", ""),
            "away_team":      l.get("away_team", ""),
            "bet_type":       l.get("bet_type", ""),
            "pick":           l.get("pick", ""),
            "sport":          l.get("sport", ""),
            "model_prob_pct": l.get("model_prob_pct", 50),
            "commence_time":  l.get("commence_time", ""),
        } for l in par.get("legs", [])])

        # Parlay is locked if any leg's game has started
        def _clean_parlay_label(raw: str) -> str:
            """Strip/replace bet_type suffixes baked into saved state labels."""
            import re
            raw = re.sub(r'\s*\(Moneyline\)', ' (ML)', raw)
            raw = re.sub(r'\s*\((Spread|Total)\)', '', raw)
            return raw.strip(" +").strip()

        allocation_rows.append({
            "rank":          f"P{j}",
            "label":         _clean_parlay_label(par["label"]),
            "game":          " / ".join(l["game"] for l in par.get("legs", [])),
            "game_time":     "",
            "sport":         "Parlay",
            "home_team":     "",
            "away_team":     "",
            "edge_pct":      par["edge_pct"],
            "contracts":     par["num_contracts"],
            "cost":          par["total_cost"],
            "profit_if_win": par["profit_if_win"],
            "pct_of_budget": round(par["total_cost"] / _current_bankroll * 100, 1),
            "confidence":    0,
            "locked":        par.get("locked", False),
            "commence_time": min((l.get("commence_time", "") for l in par.get("legs", [])), default=""),
            "bet_type":      "Parlay",
            "pick":          par["label"],
            "legs_json":     legs_json,
            "contract_price_cents": par.get("contract_price_cents", 0),
            "loss_if_lose":         par.get("total_cost", 0),
            "expected_value":       par.get("expected_value", 0),
            "conf_label":           par.get("confidence", "MEDIUM"),
        })

    # ── Format change warnings for template ──────────────────────────────────
    formatted_warnings = []
    for w in change_warnings:
        wtype = w.get("type", "")
        if wtype == "single_replaced":
            formatted_warnings.append(
                f"⚡ Bet updated: '{w['removed_pick']}' ({w['removed_game']}, "
                f"+{w['removed_edge_pct']}% edge) → '{w['new_pick']}' "
                f"({w['new_game']}, +{w['new_edge_pct']}% edge). "
                f"Reason: {w['reason']}"
            )
        elif wtype == "edge_dropped":
            formatted_warnings.append(
                f"⚠ Edge drop: '{w['pick']}' ({w['game']}) — "
                f"{w['old_edge_pct']}% → {w['new_edge_pct']}%. {w['reason']}"
            )
        elif wtype == "parlay_replaced":
            formatted_warnings.append(
                f"⚡ Parlay updated: '{w['removed_label']}' (+{w['removed_edge_pct']}%) "
                f"→ '{w['new_label']}' (+{w['new_edge_pct']}%). Reason: {w['reason']}"
            )
        elif wtype == "prop_replaced":
            formatted_warnings.append(
                f"⚡ Prop updated: {w['removed']} → {w['new']}. Reason: {w['reason']}"
            )

    # ── Yesterday's recap (settled bets post-mortem) ─────────────────────────
    try:
        from src.report.recap import build_recap
        recap = build_recap(run_date - timedelta(days=1))
    except Exception:
        recap = {"has_recap": False}

    # ── Performance summary (from settled history) ───────────────────────────
    # Each block is independent so a chart-data failure never silences the
    # prop accuracy table (and vice-versa).
    try:
        from src.data.outcome_checker import load_performance_summary
        performance = load_performance_summary()
    except Exception:
        performance = {}

    try:
        from src.data.outcome_checker import load_watchlist_performance
        watchlist_performance = load_watchlist_performance()
    except Exception:
        watchlist_performance = {
            "NHL":  {"won": 0, "lost": 0, "total": 0, "win_rate_pct": None},
            "IPL":  {"won": 0, "lost": 0, "total": 0, "win_rate_pct": None},
            "WNBA": {"won": 0, "lost": 0, "total": 0, "win_rate_pct": None},
            "MLS":  {"won": 0, "lost": 0, "total": 0, "win_rate_pct": None},
            "WC":   {"won": 0, "lost": 0, "total": 0, "win_rate_pct": None},
        }

    try:
        from src.data.outcome_checker import build_chart_data
        chart_data = build_chart_data()
    except Exception:
        chart_data = {"has_data": False}

    try:
        from src.data.outcome_checker import load_prop_accuracy
        prop_accuracy = load_prop_accuracy()
    except Exception:
        prop_accuracy = {}

    try:
        from src.data.outcome_checker import build_prop_chart_data
        prop_chart_data = build_prop_chart_data()
    except Exception:
        prop_chart_data = {"has_data": False, "hist_records_json": "[]"}

    # Build a lookup so prop cards can show the most recent settled result
    # for the same player+prop_type: {(player, prop_type): record}
    # Normalize field names: raw records use hit/actual_stat/model_line;
    # the template expects result/actual/projected.
    prop_last_result: Dict = {}
    for rec in prop_accuracy.get("recent", []):
        key = (rec.get("player", ""), rec.get("prop_type", ""))
        prop_last_result[key] = {
            "result":    "HIT" if rec.get("hit") else "MISS",
            "actual":    rec.get("actual_stat", ""),
            "projected": rec.get("model_line", ""),
            "date":      rec.get("date", ""),
        }   # later records overwrite earlier → most recent wins

    # ── Analytics before/since switch (Dec 10 2026, user) ────────────────────
    # Every number in "Props Model Accuracy" exists in three periods: all,
    # before PROPS_ERA_START and since it. The unfiltered view supplies the
    # league/type skeleton so a row missing from a period reads as zero.
    # Dates are full ISO strings (year-safe). A period is "live" (today's
    # settled cards are added by the page) only if it contains today.
    prop_accuracy_views: Dict = {}
    alt_perf: Dict = {}
    try:
        from src.config import PROPS_ERA_START, ALT_ERA_START
        from src.data.outcome_checker import (load_prop_accuracy as _lpa,
                                              build_prop_chart_data as _bpc)
        _today_iso = run_date.isoformat()
        _skel = {sp: list(types.keys())
                 for sp, types in (prop_accuracy.get("by_sport_type") or {}).items()}

        def _period_label(iso: str) -> str:
            from datetime import date as _d
            _x = _d.fromisoformat(iso)
            return f"{_x.strftime('%b')} {_x.day}, {_x.year}"

        for _key, _st, _en in (("before", None, PROPS_ERA_START),
                               ("since", PROPS_ERA_START, None)):
            _v = _lpa(start=_st, end=_en, skeleton=_skel) or {}
            prop_accuracy_views[_key] = {
                "pa": _v,
                "chart": _bpc(start=_st, end=_en),
                "live": (_st is None or _today_iso >= _st) and (_en is None or _today_iso < _en),
            }
        prop_accuracy_views["all"] = {"pa": prop_accuracy, "chart": prop_chart_data, "live": True}
        prop_accuracy_views["split_label"] = _period_label(PROPS_ERA_START)

        from src.state.alt_log import graded_shown as _alt_rows, performance as _alt_period
        _rows = _alt_rows(before_date=_today_iso)
        _sports = sorted({r["sport"] for r in _rows})
        _markets = sorted({r["market"] for r in _rows})
        from src.data.outcome_checker import hit_rate_chart as _hrc

        def _alt_chart(st=None, en=None):
            return _hrc([{"date": r["date"], "hit": r["won"]} for r in _rows
                         if (not st or r["date"] >= st) and (not en or r["date"] < en)])

        alt_perf = {
            "split_label": _period_label(ALT_ERA_START),
            "views": {
                "all": dict(_alt_period(_rows, sports=_sports, markets=_markets), live=True,
                             chart=_alt_chart()),
                "before": dict(_alt_period(_rows, end=ALT_ERA_START, sports=_sports, markets=_markets),
                               live=_today_iso < ALT_ERA_START, chart=_alt_chart(en=ALT_ERA_START)),
                "since": dict(_alt_period(_rows, start=ALT_ERA_START, sports=_sports, markets=_markets),
                              live=_today_iso >= ALT_ERA_START, chart=_alt_chart(st=ALT_ERA_START)),
            },
        }
    except Exception as _e:
        logger.warning(f"Analytics period split failed (non-fatal): {_e}")

    # ── Prop accuracy split by sport ─────────────────────────────────────────
    # load_prop_accuracy() computes by_sport across ALL settled records.
    # We previously iterated only over "recent" (last 20), which caused the
    # by-league counts to be much lower than the true totals.
    prop_accuracy_by_sport: Dict = prop_accuracy.get("by_sport", {})

    return {
        "generated_at":       _now_pacific_str(),
        "run_date":           run_date.strftime("%A, %B %d, %Y"),
        "daily_budget":       _current_bankroll,
        "nba_game_count":     nba_game_count,
        "mlb_game_count":     mlb_game_count,
        "nba_singles":        nba_singles,
        "mlb_singles":        mlb_singles,
        "nfl_singles":        nfl_singles,
        "nhl_singles":        nhl_singles,
        "all_singles":        all_singles,
        "parlays":            parlays,
        "props":              props,
        "allocation":         allocation_rows,
        "total_allocated":    round(grand_total, 2),
        "singles_allocated":  round(total_allocated, 2),
        "parlays_allocated":  round(parlay_allocated, 2),
        "reserve":            round(reserve, 2),
        "errors":             errors,
        "change_warnings":    formatted_warnings,
        "nfl_game_count":     nfl_game_count,
        "nhl_game_count":     nhl_game_count,
        "ipl_game_count":     ipl_game_count,
        "ipl_games_analyzed": max(ipl_games_analyzed, ipl_game_count),
        "has_nba":            nba_game_count > 0,
        "has_mlb":            mlb_game_count > 0,
        "has_nfl":            nfl_game_count > 0,
        "has_nhl":            nhl_game_count > 0,
        "ipl_watchlist":      ipl_watchlist,
        "has_ipl":            ipl_game_count > 0 or ipl_games_analyzed > 0,
        "wnba_watchlist":     wnba_watchlist,
        "wnba_game_count":    wnba_game_count,
        "has_wnba":           wnba_game_count > 0,
        "mls_watchlist":      mls_watchlist,
        "mls_game_count":     mls_game_count,
        "has_mls":            mls_game_count > 0,
        "wc_watchlist":       wc_watchlist,
        "wc_game_count":      wc_game_count,
        "has_wc":             wc_game_count > 0,
        "mlb_f5_singles":     mlb_f5_singles,
        "has_mlb_f5":         bool(mlb_f5_singles),
        "ligamx_watchlist":   ligamx_watchlist,
        "ligamx_game_count":  ligamx_game_count,
        "has_ligamx":         ligamx_game_count > 0,
        "cfb_watchlist":      cfb_watchlist,
        "cfb_game_count":     cfb_game_count,
        "has_cfb":            cfb_game_count > 0,
        "has_bets":           len(all_singles) > 0 or len(parlays) > 0,
        "performance":        performance,
        "has_performance":    bool(performance.get("total", 0)),
        "chart_data":         chart_data,
        "history_records":    performance.get("all_records", []),
        "run_date_iso":       run_date.isoformat(),
        "fresh_odds":         fresh_odds,
        "prop_accuracy":      prop_accuracy,
        "has_prop_accuracy":  bool(prop_accuracy.get("total", 0)),
        "prop_chart_data":    prop_chart_data,
        "prop_accuracy_views": prop_accuracy_views,
        "alt_perf":           alt_perf,
        "prop_last_result":   prop_last_result,
        "recap":              recap,
        "odds_api_credits":   odds_api_credits or {},
        "nba_top_singles":         nba_top_singles,
        "mlb_top_singles":         mlb_top_singles,
        "nfl_top_singles":         nfl_top_singles,
        "nhl_top_singles":         nhl_top_singles,
        "nba_props":               nba_props_display,
        "mlb_props":               mlb_props_display,
        "nfl_props":               nfl_props_display,
        "nhl_props":               nhl_props_display,
        "has_nba_props":           len(nba_props_display) > 0,
        "has_mlb_props":           len(mlb_props_display) > 0,
        "has_nfl_props":           len(nfl_props_display) > 0,
        "has_nhl_props":           len(nhl_props_display) > 0,
        "has_nba_singles":         len(nba_top_singles) > 0,
        "has_mlb_singles":         len(mlb_top_singles) > 0,
        "has_nfl_singles":         len(nfl_top_singles) > 0,
        "has_nhl_singles":         len(nhl_top_singles) > 0,
        "prop_accuracy_by_sport":  prop_accuracy_by_sport,
        "watchlist_performance":   watchlist_performance,
        # Calibration panel — auto-promotes between phases as shadow log data
        # accumulates. During Phase 0 (cold start) it shows "Building data" for
        # every sport×market; once Phase A kicks in, ratios appear and live
        # picks start being calibration-adjusted at the slot-ranking chokepoint.
        "calibration":             _load_calibration_panel(),
        "cap_state":               _load_cap_panel(),
        "clv":                     _load_clv_panel(),
        "alt_lines":               _load_alt_lines(run_date),
        "prop_market":             _load_prop_market_panel(),
    }


def _load_cap_panel() -> Dict:
    """
    Load the cap auto-relaxation state for the report panel. Safe-default
    on any error so the panel never breaks the report.
    """
    try:
        from src.state.cap_state import load_panel_data
        return load_panel_data()
    except Exception as e:
        logger.debug(f"Cap panel load failed (non-fatal): {e}")
        return {"has_data": False, "caps": []}
