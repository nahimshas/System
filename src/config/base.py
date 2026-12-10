"""
Global, non-sport-specific configuration.

Covers: API credentials, odds API settings, sport keys/labels,
betting parameters, cross-sport signal thresholds, and output paths.
"""

import os
from typing import List

# --- API Keys (loaded from environment / GitHub Secrets) ---
ODDS_API_KEY: str = os.environ.get("ODDS_API_KEY", "")
EMAIL_PASSWORD: str = os.environ.get("EMAIL_PASSWORD", "")
EMAIL_FROM: str = os.environ.get("EMAIL_FROM", "nahimshas@hotmail.com")
EMAIL_TO: List[str] = os.environ.get("EMAIL_TO", "nahimshas@hotmail.com").split(",")

# --- The Odds API ---
ODDS_API_BASE = "https://api.the-odds-api.com/v4"
PREFERRED_BOOK = "draftkings"
FALLBACK_BOOKS = ["fanduel", "betmgm", "bovada"]

# --- Sports keys ---
NBA_SPORT = "basketball_nba"
MLB_SPORT = "baseball_mlb"
NFL_SPORT = "americanfootball_nfl"
NHL_SPORT = "icehockey_nhl"
IPL_SPORT = "cricket_ipl"
WNBA_SPORT = "basketball_wnba"
MLS_SPORT = "soccer_usa_mls"
SPORT_LABELS = {
    NBA_SPORT: "NBA",
    MLB_SPORT: "MLB",
    NFL_SPORT: "NFL",
    NHL_SPORT: "NHL",
    IPL_SPORT: "IPL",
    WNBA_SPORT: "WNBA",
    MLS_SPORT: "MLS",
}

# --- Active-season calendar (month numbers) ---
# Used by main.py to skip analysis for leagues not currently in-season.
# Months are 1-indexed. Overlapping months (e.g. NBA/NHL both in Oct-Apr) are fine.
SPORT_ACTIVE_MONTHS = {
    "nba": list(range(10, 13)) + list(range(1, 7)),   # Oct – Jun (regular + playoffs)
    "mlb": list(range(3, 12)),                          # Mar – Nov
    "nfl": list(range(9, 13)) + [1, 2],                # Sep – Feb
    "nhl": list(range(10, 13)) + list(range(1, 7)),    # Oct – Jun
    "ipl": [3, 4, 5],                                  # Mar – May
    "wnba": [5, 6, 7, 8, 9],                           # May – Sep
    "mls":  list(range(2, 12)),                        # Feb – Nov
}

# --- Betting parameters ---
DAILY_BUDGET: float = float(os.environ.get("DAILY_BUDGET", "100"))
# ⚠️ BANKROLL RESET (user's decision, Dec 2 2026). The morning reconcile
# recomputes the bankroll from the ledger, so writing $100 into
# state/bankroll.json alone is undone next morning. The bankroll is instead
# BANKROLL_RESET_AMOUNT + P&L of every settled record dated on/after
# BANKROLL_RESET_DATE. history.json keeps every record — all-time P&L and
# every results panel are unchanged; only the sizing base moved. Before the
# reset the bankroll sat at the $10 floor (all-time P&L -$122.13), where no
# Kelly stake bought one contract and the card was empty.
BANKROLL_RESET_DATE: str = "2026-12-02"
BANKROLL_RESET_AMOUNT: float = 100.0
ROBINHOOD_COMMISSION: float = 0.02   # $0.02 per contract bought (Kelly sizing: flat, conservative)
# ⚠️ ACTUAL Robinhood fees for the user's account (Robinhood Gold), verified on
# a real fill Dec 3 2026: 30 contracts @ $0.82 -> "Commissions and fees $0.32,
# you saved $0.07 with Gold", notional $24.60. Per ORDER, each rounded UP to
# the cent: commission = GOLD_RATE x n x p(1-p) capped at 1c/contract
# (0.05*30*0.1476 = 0.221 -> 0.23; non-Gold 10% hits the 1c cap = 0.30, the
# $0.07 saved), plus exchange fee = EXCHANGE_RATE x n x p(1-p) (0.0886 -> 0.09).
# Used by the PROP pay gate. Near 50c this is ~1.5c/contract, so the flat 2c
# above stays as a slightly conservative sizing assumption.
ROBINHOOD_COMMISSION_RATE: float = 0.05     # Gold (10% without)
ROBINHOOD_COMMISSION_CAP: float = 0.01      # per contract
EXCHANGE_FEE_RATE: float = 0.02
# ⚠️ PROPS PROFIT TARGET (user's rule, Dec 2 2026): a prop is only shown if a
# PROP_TARGET_STAKE bet on it, after the per-contract commission and whole
# contracts, wins at least PROP_MIN_PROFIT. $4 on $25 works out to a price
# cap of ~85c. The user's aim is "safest win with a decent pay": this cap
# supplies "decent pay", ranking by h/(n+1) supplies "safest". Display-only —
# nothing is staked on props; these numbers only gate which props appear.
PROP_TARGET_STAKE: float = 25.0
PROP_MIN_PROFIT: float = 4.0
# Analytics before/since split dates (user, Dec 10 2026). FULL ISO dates on
# purpose: every comparison is on "YYYY-MM-DD" strings, which order correctly
# across a year change — never compare month/day alone.
#   PROPS_ERA_START — the hit-rate selector + $4-on-$25 pay rule (Dec 2 2026).
#   ALT_ERA_START   — alt lines ranked by probability, <= 85c (Dec 9 2026);
#                     Dec 7-8 were the old growth-ranked long shots.
PROPS_ERA_START: str = "2026-12-02"
ALT_ERA_START: str = "2026-12-09"
# ⚠️ QUARTER Kelly since Nov 27 2026 (was 0.50 = half Kelly).
# Kelly sizes a bet off a KNOWN edge. Measured over 261 budget picks since
# Oct 1 2026 the realised edge is -0.5pp vs the market (z=-0.15) with CLV
# -0.50pp — i.e. indistinguishable from zero, and if anything negative. Half
# Kelly on a zero-or-negative edge is pure variance with negative drift, and
# it is what took the bankroll from $23 (Nov 7) to the $10 floor (Nov 22) on
# a win rate that barely moved. Raise this ONLY after a market passes
# market_test.py + CLV >= 0 + positive ROI in both halves of a time split.
# Checkpoint: kelly_quarter_plus_exposure_cap.
KELLY_FRACTION: float = 0.25          # 1/4 Kelly
# ⚠️ TOTAL daily exposure cap, as a fraction of the rolling bankroll.
# robinhood_kelly() is called ONCE PER PICK with the FULL bankroll as its
# budget (main.py `_resize_with_calibrated_probs`), and the ~5 singles + 2
# parlays that reach the card are then summed — so nothing ever constrained
# the DAY. `reserve` on the report is display-only and clamped at zero, so it
# never restrained anything either. Measured across 207 betting days: median
# day staked 36% of bankroll, mean 58%, p90 163%, max 204%, and 39 days
# staked MORE THAN THE ENTIRE BANKROLL. Enforced in cap_total_exposure().
MAX_DAILY_EXPOSURE_PCT: float = 0.10  # 10% of bankroll across ALL bets per day
MIN_EDGE: float = 0.03                # minimum 3% edge to recommend (analyzers + display pools)
BUDGET_MIN_EDGE: float = 0.05         # Jul 4 2026 optimization: budget (real-money) entry requires ≥5% effective edge — sub-5% edges showed no win-rate relationship (noise); display/watchlist/logs keep MIN_EDGE
MAX_SINGLE_BETS: int = 5              # max single-game bets per day
# At most this many BUDGET singles on the same game. Two picks on one game are
# correlated by construction, and can be near-opposites: Aug 10 2026 the card
# held "Athletics +1.5" AND "Rays ML" on the same game — both win only if the
# Rays win by exactly 1, so one was almost certainly dead on arrival while we
# paid vig on both. Display pools are NOT limited; this gates budget only.
MAX_BUDGET_BETS_PER_GAME: int = 1
MAX_PARLAYS: int = 2                  # max 2-leg parlay recommendations
MAX_PROPS_PER_SPORT: int = 5          # top-5 props per sport on each league tab (was 6; set to 5 Dec 1 2026)
MIN_PARLAY_LEG_EDGE: float = 0.025   # each parlay leg must have ≥ 2.5% edge

# ── Display / today's-card gating (DISPLAY-ONLY — never affects logging) ──────
# What the PWA shows and the today's card bets is filtered by these; the shadow
# log and decision log keep recording EVERY candidate for analysis regardless.
#   • PWA_HIDDEN_MARKETS — markets the model is structurally bad at (negative CLV
#     everywhere). Gated from display + budget, still fully logged.
#   • PWA_MODEL_PROB_FLOOR — hide picks the model itself rates below this to win.
#     The deep-longshot tail is where the model is most overconfident and CLV is
#     least reliable, and realized ROI there is negative. 0.38 keeps the proven
#     40–50% bucket while cutting the <40% longshots. Still logged.
PWA_HIDDEN_MARKETS: frozenset = frozenset({"Total", "Draw"})

# Markets that DISPLAY and LOG but never receive real money, regardless of edge.
# Used for new/unvalidated markets serving a probation period: they accumulate
# decision-log rows, CLV, and calibration exactly like live markets, but the
# budget filter in main.py refuses them. Graduation is a checkpoint decision
# (market_test.py + CLV >= 0 + positive ROI in both halves of a time split) —
# the same bar the MLB full-game markets failed in Aug 2026.
# First-5-innings suite added Aug 2026 (watchlist probation).
# F5 odds cost extra credits: the Odds API serves first-5-innings markets ONLY
# from the per-EVENT endpoint (~3 credits per game, vs 3 for a whole sport on
# the bulk endpoint). Flip the ENABLE_F5_ODDS GitHub Actions variable to "false"
# to stop fetching them without a code change — the analyzer then simply sees no
# F5 markets and produces no F5 picks. (Same emergency-brake pattern as
# DISABLE_CLV_STAMPING.)
ENABLE_F5_ODDS: bool = os.environ.get("ENABLE_F5_ODDS", "true").lower() not in ("0", "false", "no")

BUDGET_EXCLUDED_MARKETS: frozenset = frozenset({
    "F5 Moneyline", "F5 Tie", "F5 Spread", "F5 Total",
})
PWA_MODEL_PROB_FLOOR: float = 0.38

# --- Schedule load (7-day fatigue) ---
# Applied when a team has played many games in the last 7 days
SCHEDULE_LOAD_THRESHOLDS = {5: 0.01, 6: 0.02, 7: 0.03}  # games_in_7d → penalty

# --- Line movement signal ---
LINE_MOVE_THRESHOLD = 0.03           # 3% probability shift triggers sharp-money signal

# --- Output ---
REPORT_DIR = "docs"
REPORT_FILE = "index.html"

# --- Performance history ---
HISTORY_FILE = "state/history.json"
