# Sports Betting Analysis System — Claude Session Guide

## ⚠️ Only one real system exists — read this first

The sole source of truth is `/Users/nahim/Documents/GitHub/System/`.

**Stale copies that no longer exist (do not look for them):**
- `/Users/nahim/Documents/GitHub/System/sports-betting-system/` — old NBA+MLB-only prototype, deleted from git May 2026
- `/Users/nahim/Desktop/Claude Projects/Code Projects/sports-betting-system/` — same old prototype, deleted May 2026

If you are running from a working directory other than `/Users/nahim/Documents/GitHub/System`, stop and redirect to the correct path before doing anything.

---

## Who you're working with
The user does not write code. All requests come conversationally ("add MLS", "make WNBA a budget sport", "add NFL props", "why isn't the pick showing up"). Implement changes fully, commit, and summarize. Never ask the user to edit a file or run a command — tell them what workflow button to press if anything is needed on their end.

## Project location
`/Users/nahim/Documents/GitHub/System`

## Full project memory
The canonical deep-reference file is:
`/Users/nahim/.claude/projects/-Users-nahim-Desktop-Claude-Projects-Code-Projects/memory/project_sports_betting.md`

Read it at the start of any session that involves model changes, new sport integration, bug fixing, or anything beyond simple template edits. It contains the complete architecture, all design decisions, all known bugs and their fixes, and step-by-step guides for common tasks.

---

## What the system does
Runs daily at 9am PDT (GitHub Actions). Fetches odds for **budget** sports (NBA/MLB/NFL/NHL) and **watchlist** sports (IPL/WNBA/MLS/WC/LigaMX/CFB), runs edge models, picks top-5 singles + parlays + props, saves state, generates an HTML report, deploys to GitHub Pages, and sends an email. A nightly Results Snapshot workflow (dispatched by the user's debrief routine at ~10:50pm) resolves results AND captures closing lines (CLV) for every pick; a CLV governor automatically gates negative-CLV markets out of the budget pool.

## ⚠️ WHERE THE REPORT IS ACTUALLY SERVED — read before touching docs/ or sw.js

There are **TWO** hosts, and they behave differently:

| host | what it is | cache headers |
|---|---|---|
| **`https://system-83q.pages.dev`** | **Cloudflare Pages — THE PWA the user actually opens.** Auto-deploys from `main` (CF git integration, no workflow in this repo). | `public, max-age=0, must-revalidate` |
| `https://nahimshas.github.io/System/` | GitHub Pages mirror | `max-age=600` |

⚠️ **ALWAYS verify front-end behaviour against `system-83q.pages.dev`.** Measuring
the github.io mirror and "fixing" what you find there broke the PWA outright on
Oct 21 2026: GitHub Pages' `max-age=600` looked like a staleness bug, the
no-store navigation rewrap shipped to fix it, and Cloudflare's **301 redirect of
`/index_spa.html` → `/index_spa`** then made every launch fail with
*"Response served by service worker has redirections"*. Cloudflare already sends
`max-age=0`, so there was nothing to fix.

⚠️ **Cloudflare Pages ≠ the Cloudflare Worker.** The Worker
(`notifications-worker/`) handles push notifications and KV and deploys via
`deploy_worker.yml`. Pages serves `docs/` and has no workflow here at all —
which is exactly why it is easy to forget it exists.

---

## Architecture in one paragraph
Every sport has a **module** (`src/sports/{sport}.py`) that implements `fetch_games`, `fetch_context`, `analyze_games`, `fetch_props`, and `settle`. Modules are registered in `src/sports/registry.py` with **capability flags** (`enters_budget`, `in_main_display_pool`, `has_props`, etc.). `src/main.py` runs **one loop** over the registry — no per-sport if/else blocks exist anywhere in main.py. The flags tell the loop where to route each sport's picks automatically.

⚠️ **The registry is necessary but NOT sufficient.** Several surfaces outside main.py still need the sport — and every one that was ever hand-written has broken silently. See the "hardcoded sport lists" rule below.

---

## Common user requests → what to do

| User says | What it means technically |
|---|---|
| "Add [sport]" | Create stats module + edge model + sport module + registry entry + report tile. See memory file "HOW TO ADD A NEW SPORT". |
| "Make [sport] a budget sport" | Flip 3 flags in `registry.py`: `enters_budget=True`, `enters_parlays=True`, `track_in_main_history=True`. See memory file "HOW TO GRADUATE". |
| "Add props to NFL" | Implement `fetch_props()` in `src/sports/nfl.py` + the model in `props_analyzer.py` + flip `has_props=True` in registry. No main.py changes. |
| "The pick isn't showing up" | Check: is the sport active this month? Is it in `leagues`? Did `fetch_games` return games? Did `analyze_games` return picks above `min_edge`? Is it a subsequent run overwriting morning picks? |
| "Add [sport] to the watchlist" | Same as "add [sport]" but watchlist-only: `enters_budget=False`, `in_main_display_pool=False`. **Then grep for every hand-written sport list** (ESPN map, settlement, tiles, shadow settler) — the registry entry alone leaves the sport unpolled and unsettled, silently. |
| "No logos / no live scores for [sport]" | The sport is missing from the `ESPN` map in `_report_js.html`. Adding the key is only half — `SCOREBOARD_SOURCES` must actually consume it (it is derived from the map now; keep it that way). |
| "The [sport] tile shows no wins/losses" | Nothing is settling it. Check `WATCHLIST_SETTLERS` in `outcome_checker.py` and that `load_watchlist_performance()` counts it. |
| "CLV is missing for [sport]/[market]" | Check the per-market table in `health_report.py` output. Either the team map cannot resolve the name, or we quoted a line Kalshi does not list (look for the NOT BUYABLE warning in the run log). |
| "Update the result for [game]" | Add the settled record to `state/watchlist_history.json` with correct `result: "WON"` or `"LOST"`. |
| "Run the code-only deploy" | Tell them: Actions → Daily Betting Report → Run workflow → check "code_only" → Run workflow. |
| "Reset today's picks" | Tell them: Actions → Daily Betting Report → Run workflow → check "Reset state" → Run workflow. |

---

## Key files to know immediately

| File | What's in it |
|---|---|
| `src/sports/registry.py` | REGISTRY dict — the single source of truth for all sports and their flags |
| `src/sports/base.py` | SportCapabilities dataclass + Sport Protocol |
| `src/sports/{sport}.py` | One module per sport — fetch/context/analyze/props/settle |
| `src/main.py` | `run()` function — registry-driven loop, state management, report build, shadow log + calibration + cap state hooks |
| `src/config/base.py` | Shared constants: `MIN_EDGE`, `DAILY_BUDGET`, sport API keys, etc. |
| `src/config/{sport}.py` | Per-sport model constants (home advantage, spread std, weights, etc.) |
| `src/models/edge_finder.py` | All `analyze_{sport}_game()` functions + `_apply_credibility_cap_dispatched()` (mode-aware) + `_stamp_recs_calibration()` |
| `src/state/shadow_log.py` | Append/update-only pick log → calibration data (month-sharded). `record_picks()`, `settle_from_history()`. |
| `src/state/calibration.py` | Auto-phase calibration engine. `effective_edge(rec)` is the slot-ranking chokepoint. `persist_state()` writes the panel snapshot. |
| `src/state/cap_state.py` | Self-tuning cap values + mode upgrades (hard clip → tanh saturation). `get_current_cap()`, `get_current_cap_mode()`, `evaluate_and_adjust_caps()`. |
| `src/report/templates/report.html` | ~3200-line template — read with offset/limit, never all at once. Includes "Model Calibration Status" + "Credibility Cap Auto-Adjustment" panels at bottom. |
| `state/picks_YYYY-MM-DD.json` | Today's locked picks |
| `state/shadow_log/YYYY-MM.json` | Monthly sharded log of every produced pick + cap flags + outcome |
| `state/calibration_state.json` | Per-(sport, market_type) phase + ratios snapshot (panel reads this) |
| `state/cap_state.json` | Per-sport current cap value, current mode, adjustment history |
| `state/watchlist_history.json` | All-time watchlist results (NHL/IPL/WNBA/MLS) |
| `state/watchlist_pending.json` | Rolling IPL picks in-progress |
| `backfill_shadow_log.py` | One-time root script — imports historical settled picks into shadow log |
| `src/data/closing_lines.py` | CLV capture via the **paid Odds API** — OFF by default since Aug 25 2026 (`ENABLE_ODDS_API_CLV=true` resumes it). Kalshi is the primary feed. |
| `src/data/kalshi.py` | **Kalshi/Robinhood client + resolver.** `resolve_pick()` maps our picks onto the contract we would actually buy. ⚠️ Matches on the **ticker segment**, never the rules prose (Kalshi's prose is inconsistent between series for the same game). `_ladder_points()` + the NOT BUYABLE warning. Non-MLB callers MUST pass `series_map=`. |
| `src/data/kalshi_pricing.py` | **THE PRICE SOURCE for every budget sport since Oct 27 2026.** `price_source_for(sport)` routes; `fetch_games_routed(...)` builds a slate from Kalshi order books and falls back to the Odds API only when Kalshi has nothing AND ESPN says games exist. `discover()`, `_mid()` (rejects quotes wider than `MAX_SPREAD_CENTS=10` — untraded 2c/98c books otherwise read as 50%), `_best_spread()`, `_best_total()`, `compare_picks()`, `map_health()`. |
| `src/models/prop_hit_rate.py` | **The props selector since Dec 1 2026.** `select_props()`, `evaluate()` (`h/(n+1)`), `kelly_growth()`. Fed by `kalshi_props.fetch_prop_ladder()` + `player_logs.py`. NBA Yes-only via `TRADABLE_SIDES`. Display-and-log only. |
| `src/data/kalshi_clv.py` | Kalshi CLV passes over the shadow + decision logs. `SPORT_SERIES`, `prices_at()` (1-minute candles, 15-min windowed mean), `_anchor_series()`. |
| `src/data/team_names.py` | `expand_city()` — the feed says "NY Jets", our maps and ESPN say "New York Jets". **One module on purpose:** this single mismatch broke CLV *and* settlement in ways that look unrelated. |
| `src/data/cfb_stats.py` | College football **SRS margin ratings** (points, no Elo→points conversion). `compute_srs()`, `effective_games()`, `rating_for()`. |
| `src/state/execution_log.py` + `state/execution_log/` | Fill-price measurement — what a resting bid would have cost vs what we assumed. |
| `tools/hooks/pre-commit` + `install.sh` | Blocks committing locally-generated `docs/` and `state/picks_<today>.json`. **A fresh clone must run `sh tools/hooks/install.sh`** (git does not version `.git/hooks`). Override: `ALLOW_GENERATED=1 git commit`. |
| `notifications-worker/src/tracking.js` | **Checked-bet pushes (Dec 12 2026).** The "○ Track" check on prop / alt / game cards posts that phone's bets to `/track` (keyed by its own push subscription = per person). Cron reads ESPN summaries and pushes every prop stat change (quiet once decided; **yards never decided mid-game**), every score for non-basketball game bets, and for basketball only start / quarter ends / total clinch / debounced + rate-limited flips / final. A checked bet ignores the tab bell. Checked bets show in an automatic **Tracking** tab (visible only while something is checked, earliest start first) and CLEAR when the morning run publishes a new report date — never on a code-only deploy (same date), never by clock time. ⚠️ ONE state key, written BEFORE sending (free-tier 1,000 KV writes/day). ⚠️ `propStat` is a PORT of the PWA's `propLiveStat` — `tests/test_bet_tracking.py` runs both; change both. |
| `src/state/clv_governor.py` | Phase-gated budget gating per (sport, market_type) by average CLV. `clv_gate(rec)`, `persist_state()` → `state/clv_state.json` |
| `backfill_clv.py` + `clv_backfill.yml` | Throttled historical CLV backfill (workflow button, ~900 credits/run, idempotent — run until "Nothing left to backfill") |
| `state/clv_state.json` | Per-market CLV snapshot — read by the CLV panels (classic report + PWA Analytics tab) |
| `src/state/decision_log.py` | Full candidate + feature archive (both sides of every market, made + rejected) → `state/decision_log/YYYY-MM.json`. Pure analysis layer, separate from the shadow log. `record_candidates()`, `update_decision_log_clv` (in closing_lines), `settle_decision_from_scores()`. See "Decision log" below — **has a maintenance rule**. |
| `docs/debrief_routine_prompt.md` | Canonical CLV-aware nightly debrief routine prompt (credential placeholders — real tokens live only in the user's routine) |
| `tools/analysis/backtest.py` | **Canonical backtest engine** — reconstructs MLB probs from decision-log features, sims daily budget selection at realistic 4.5% vig. `--set KEY=VAL` variants, `--pattern-only`. ⚠️ Its `LIVE` dict must match shipped constants (guarded by `tests/test_backtest_live_sync.py`). NEVER rebuild backtests in scratchpads — use/extend this. |
| `tools/analysis/market_test.py` | **The decisive test: do our features beat the market?** Time-split logistic regression (market-price-only vs market+features), pure numpy. Aug 2026: MLB features WORSEN out-of-sample log-loss in all 3 markets = no incremental signal. Run this on ANY new market before betting it. |
| `tools/analysis/pattern_search.py` | Brute-force profitable-pattern hunt (ROI first, CLV ignored), with discovery/validation time split + multiple-comparisons discipline. Aug 2026: 28 segments, zero survivors. |
| `tools/analysis/health_report.py` | Read-only health checks + automatic checkpoint evaluation + deterministic alerts (drawdown, log liveness, bankroll drift). Run any time: `python3 -m tools.analysis.health_report` |
| `tools/analysis/checkpoints.json` | **Pre-registered model-change evaluations** with explicit pass/fail rules + dates. ⚠️ RULE: every model change ships with a checkpoint entry here; resolved ones get `status`+`resolution`, never deleted. A `note` checkpoint is also the project's **durable reminder** mechanism — the weekly health report raises ACTION_NEEDED once its `evaluate_after` arrives. |
| `src/report/debrief_builder.py` | Deterministic nightly debrief page (docs/debrief_latest.html + debrief_history.json) built from the results snapshot inside `results_snapshot.yml` — verdict templates, canonical-signal regex map, ESPN-headline narratives, no-downgrade guard. The Claude routines are PAUSED (lost write access Jul 2026); workflows are the entire automation surface. |
| `docs/health_routine_prompt.md` | Canonical prompt for the (PAUSED) weekly Claude routine — publishing now lives in `.github/workflows/health_report.yml` (Sundays 8am PT + external cron) |
| `docs/DEVELOPMENT_PLAN.md` | Feature roadmap + model change log |

---

## Config file — which one to use

All config lives in the `src/config/` package: per-sport constant files (`nba.py`, `mlb.py`, etc.) + `base.py` for shared constants. `__init__.py` re-exports everything so `from src.config import X` works everywhere.

**Rule:** When adding a new constant for an existing sport, add it to `src/config/{sport}.py` and re-export it from `src/config/__init__.py`. When adding a new sport, create `src/config/{sport}.py` and add the import to `src/config/__init__.py`.

> Note: a legacy single-file `src/config.py` existed before the package refactor and was deleted May 2026 (it was shadowed by the package and never loaded). Do not recreate it.

---

## Self-calibration system (added May 2026)

A fully autonomous feedback loop. **Do not work around it manually** — it self-tunes within hard safety bounds. The user expects "set and forget".

| Concept | Where | Quick reference |
|---|---|---|
| Shadow log | `src/state/shadow_log.py` + `state/shadow_log/YYYY-MM.json` | Stable key = `date\|sport\|game\|market_type\|pick_side`. Idempotent. Game-locked after `commence_time`. |
| Calibration phases | `src/state/calibration.py` | Phase 0 (n<100, no adjustment) → A (single ratio) → B (4-bucket) → C (reserved). Auto-promoted per `(sport, market_type)`. |
| Effective edge | `effective_edge(rec)` | The slot-ranking chokepoint in `_slot_sort_key`. `raw_edge × calibration_ratio`. Always 1.0 ratio in Phase 0. |
| Cap auto-tuning | `src/state/cap_state.py` | Counterfactual: cap-fired entries → `raw_mae` vs `capped_mae`. Widen / tighten / keep. Bounded [0.05, 0.30]. Throttled 30 days per cap. |
| Cap mode upgrades | `_apply_credibility_cap_dispatched()` | Mode 0 = hard clip, Mode 1 = tanh saturation. Promoted to Mode 1 when ≥ 200 firings show tanh MAE < hard MAE by ≥ 1.5%. Throttled 60 days. |
| Analyzer integration | `_stamp_recs_calibration()` in `edge_finder.py` | Called at end of every `analyze_*_game()` to stamp raw_prob + cap trigger flags onto each pick. |
| Backfill | `backfill_shadow_log.py` | One-time root script. Already run once — re-running is idempotent (skips existing keys). |

**Key invariants — do not break:**
- Every shadow log / calibration / cap call site in `main.py` is wrapped in try/except — failure must never block the report.
- `get_current_cap()` always falls back to the constant defined in `edge_finder.py` (e.g. `NBA_CRED_CAP`) if cap_state is unavailable.
- Hard safety bounds (`CAP_MIN=0.05`, `CAP_MAX=0.30`) override any counterfactual recommendation.
- Phase 0 behaviour must be byte-identical to pre-deployment (identity adjustment, raw edges used).

Full deep reference: see "Self-Calibration System" section in the project memory file.

---

## ⚠️ PRICE SOURCE — Kalshi is primary, the paid Odds API is gone (Oct 27 2026)

The paid Odds API subscription is **cancelled**. Prices for every budget sport now come from
**Kalshi order books** (`src/data/kalshi_pricing.py`), which is the book we actually trade in —
so open and close are finally measured at the same venue.

| sport | priced by | why |
|---|---|---|
| MLB, NBA, NFL, NHL, WNBA, MLS, Liga MX | **Kalshi** | verified static team map → discovery works |
| CFB | **Kalshi**, ESPN-anchored | no static map and no usable Kalshi date — see below |
| IPL, WC | Odds API (**free tier**) | no per-match Kalshi book — see below. WC's series ticker was never verified live, and the next World Cup is 2030 |

⚠️ **KALSHI DOES CARRY IPL — but only the TOURNAMENT WINNER** (verified live Oct 29
2026). Event `KXIPL-27`, ten markets `KXIPL-27-<TEAM>` titled "Will <team> win the
IPL?", closing 2027-06-20, quoted two-sided. That is **not** the per-match moneyline
our model prices, and `KXIPLGAME` / `KXIPLMATCH` / `KXCRICKET` all return nothing
while the season is months away. Do not repeat the flat claim that "Kalshi has no
IPL markets" — it is false, and the distinction that matters is per-match vs
outright. Whether a per-match book appears at season start can only be answered on
live data. Checkpoint `ipl_on_kalshi`, dated 2027-03-05 (BCCI has signalled a
Mar 10 – May 15 2027 season; no official schedule yet).

⚠️ **THE ODDS API KEY IS DEAD (401 since Oct 29 2026).** Cancelling the paid plan
deactivated the key rather than downgrading it, so the "free tier" row above is
aspirational until a new key is added. IPL and WC are both out of season, so
nothing is currently affected — but a silent 401 is what took CFB down for a day.

⚠️ **CFB IS ESPN-ANCHORED, NOT KALSHI-ANCHORED** (`_ESPN_ANCHORED` +
`_discover_espn_anchored` in `kalshi_pricing.py`). Kalshi's college tickers carry
a **placeholder date**: `KXNCAAFGAME-26OCT30ARIZTTU` is Arizona at Texas Tech,
which ESPN kicks off `2026-10-31T16:00Z`, and `occurrence_datetime` (03:00Z) is
not the kickoff either. Filtering that book by Kalshi's date drops the whole
Saturday slate (36 games read as Friday's) and keeps the wrong ones — so the
ticker's team ORDER cannot be trusted to encode home/away either. ESPN therefore
supplies the slate, kickoff, homeAway flags and neutral-site flag; Kalshi supplies
only prices, joined by team within a ±2-day window.
- **Two join keys, and neither suffices alone.** Structural NAME matching resolved
  43/47 games on 2026-10-31; ticker ABBREVIATION resolved a different 40/47 (ESPN
  says `NCSU` where Kalshi says `NCST`; ESPN says "App State" where Kalshi says
  "Appalachian St."). Together: **52/52** across three slates. `_cfb_norm` folds
  accents via NFKD first — "San José State" vs "San Jose St." otherwise matches
  nothing, and that is a generic fix, not a per-school alias.
- **`groups=80` (FBS) is load-bearing**, not a tidiness flag: Kalshi lists FCS
  games too, and the SRS model rates FBS only.
- **`neutral_site` is now actually set.** The Odds API path never set it at all, so
  every CFB game was silently modelled with a 2.6-point home advantage. 2 of 47
  games on the measured slate are genuinely neutral.
- **Thin books are expected.** First run: 47/47 games and 47 moneylines, but only
  12 spreads and 15 totals survive the 10c liquidity filter — CFB spread/total
  books have median open interest of ZERO. That is the filter working.
- Checkpoint: `cfb_on_kalshi`, evaluate after Dec 15 2026. CFB stays watchlist-only.

- **Routing happens at one place only** — the `fetch_games_routed(...)` call in `main.py`. Never add a
  per-sport branch; add the sport to `KALSHI_PRICEABLE` (and give it a team map in `kalshi.py`, or
  add it to `_ESPN_ANCHORED` if Kalshi cannot be trusted to date its own games).
- ⚠️ **`get_last_api_error()` IS MODULE-GLOBAL AND STICKY.** It stays set until the next Odds API
  call, so a Kalshi-priced sport with a genuinely empty slate will inherit the PREVIOUS sport's
  error and report a failure it never had. Liga MX did exactly that on Oct 29 2026, wearing CFB's
  dead key on a day it simply had no fixtures. Only read it when `_price_src == "oddsapi"`.
- **`PRICE_SOURCE=oddsapi` forces the old path for everything, no deploy needed.** Reverse switch if
  Kalshi misbehaves — only useful while a free-tier key exists.
- **Edges got SMALLER, not bigger** (measured before shipping: NBA median +7.8% vs +10.2%,
  NHL +8.7% vs +10.5%). A two-sided midpoint carries less overround slack than a multi-book no-vig
  consensus. That is the safe direction; if edges ever *inflate* after a change here, stop.
- **An empty Kalshi slate is ambiguous**, so `_espn_game_count()` cross-checks before warning. NFL on a
  Tuesday must be silent — ⚠️ an alert that fires every quiet day is one the reader learns to ignore,
  which is exactly how the earlier silent failures survived for days.
- ⚠️ **KALSHI HAS NO START TIME.** `occurrence_datetime` == `expected_expiration_time` is the expected
  SETTLEMENT moment — ~3h after tip for an NBA game. `stamp_game_types()` now overwrites
  `commence_time` from ESPN's authoritative `date` when they differ by >10 min (no extra API calls;
  it already matched ESPN events there). This is NOT cosmetic: commence_time drives the shadow log's
  **game lock** and the **Kalshi CLV closing sample**, so a late stamp leaves picks editable
  mid-game and samples the "close" after the market has resolved. Two silent bugs surfaced with it:
  `_team_match` could not match ESPN's own "LA Clippers" to our "Los Angeles Clippers" (fixed via
  `team_names.expand_city()` — use that module, never a second alias list), and `_ESPN_PATHS` was a
  hardcoded literal missing ligamx/wc/cfb (now DERIVED from the settlement maps).
- ⚠️ **A MARKET PINNED AT EXACTLY THE CREDIBILITY CAP IS A BROKEN INPUT, NOT AN EDGE.** Read
  `model_prob_raw`, not the post-cap number — the cap flattens a 47pp error into a tidy-looking
  +10%. Oct 28 2026: every MLS team's attacking xG read 0.0 because the ASA field is `xgoals_for`
  and the code tried `xGoals`/`xgoals`/`xgf`, while `xgoals_against` happened to be in the
  defensive fallback list and worked. ⚠️ **One-sided breakage hides itself**: the model still ranked
  teams correctly off xGA, so MLS moneylines stayed calibrated to 2.2pp and the card looked fine,
  but expected goals collapsed to ~1.3 vs a market implying ~2.9 — so every total was "Under" at
  the capped +10% and draws were inflated. Fixing it took MLS's raw gap from 39.8pp to **3.9pp** and
  produced 15 moneyline picks where there had been zero. The tell was MLS emitting ONLY Draw and
  Total picks, never a moneyline.
- ⚠️ **SPREAD SIGN: assert that the moneyline and the spread agree on who is favoured.** Each Kalshi
  spread rung's ticker names the **favoured** side (`...-SAS14` = "San Antonio wins by over 13.5"),
  so `home_spread`'s sign depends on whether that side is our home team. `_best_spread` must be
  handed the home team's **ticker abbreviation** ("UTA"), never its display token ("Utah", which is
  what `_team_token` returns and can never match a ticker). On Oct 28 2026 the orientation test
  compared a rung's suffix against the first three characters of that same suffix, so it was always
  True: every spread was signed "home favoured", right by luck when home was the favourite and
  **inverted whenever the away team was favoured** (9 of 17 games). All 8 NBA spread picks came out
  as "+X.5" underdogs near 50c — including "San Antonio +12.5" for a 13-point favourite, while the
  same game's moneyline correctly had them at 84.5%. **Real money was staked on inverted lines.**
  Fixing it dropped NBA median edge from cap-pinned ~15% to +6.8%, cap firing from 70% to 37%, and
  NBA raw |model−market| from 17.2pp to 12.1pp — the pre-switch baseline, which also proved Kalshi
  pricing had NOT inflated edges. Pinned by `TestSpreadOrientation`.
- ⚠️ **PROPS = HIT-RATE SELECTOR ON THE KALSHI LADDER (Dec 1 2026). DISPLAY-AND-LOG ONLY — never money.**
  The projection props model (Oct 27 rebuild, `shrink_projection()`) is no longer called by any sport.
  NBA/MLB/NFL/NHL `fetch_props()` all return `prop_hit_rate.select_props(...)`: every Kalshi rung and
  side (`kalshi_props.fetch_prop_ladder`) is scored against the player's ESPN game log
  (`player_logs.py`). Estimate `h/(n+1)` (the user's "add one game, one miss"); gate estimate − price
  ≥ 3pp, ≥ 8 games, log must include the player's **team's** last completed game; **rank by
  `h/(n+1)` first, Kelly growth as tie-breaker** (user's spec Dec 2 2026; was growth-only Dec 1) via
  `prop_hit_rate.rank_key()` — the ONE ordering used by the selector, the re-run merge and the page
  (the page used to re-sort by HIGH/MEDIUM then edge). Never edge, never the Wilson bound; one pick
  per player; top 5 per tab. **Pay gate (user, Dec 2):** a $25 bet must win ≥ $4 after commission +
  whole contracts (`meets_profit_target`, effective cap 85¢ on the real Robinhood Gold fee schedule `order_fees`, verified on a fill Dec 3; `PROP_TARGET_STAKE`/`PROP_MIN_PROFIT`).
  **`BROKER_MIN_RUNG`** in `kalshi_props.py`: NBA rebounds start at 4+ at the broker though Kalshi
  lists 2+ — like Yes-only, invisible in the feed; ask the user before adding floors for other props.
  - **User decisions, do not reverse:** hit rate IS the selector; depth/volume are logged, never
    selecting; no "experimental" labels or new tabs; Analytics tile "Props vs Market".
  - ⚠️ **NBA is Yes-only** (`TRADABLE_SIDES` in `kalshi_props.py`): the user's broker refuses No on NBA
    props, and Kalshi still quotes `no_ask_dollars` — **the feed cannot reveal this**. NHL/NFL are
    user-verified two-sided. Unlisted sports default to both; ask the user before adding one.
  - **PROP CLV + DEBRIEF (Dec 2 2026, display-and-log only).** `kalshi_clv.update_prop_log_kalshi_clv()` stamps `kalshi_prob_at_pick/close` + `kalshi_clv` on EVERY prop-log row (made and rejected): Kalshi mid at `first_seen_at` vs 15-min mean before `commence_time`, 1-minute candles, ONE fetch per ticker (No = mirror of Yes), 3 attempts max. Runs in `results_snapshot.py` (with a nightly `prop_log.settle`) and as a 3-day self-heal in `main.py`. Rows carry `kalshi_ticker` since Dec 2; older rows are looked up via `_prop_ticker_index` (includes INACTIVE markets — a late-scratched player's rungs go inactive, e.g. Towns Dec 2). The debrief shows the card's props (`_props_for`: result, actual, CLV, "$25 bet" line, VOID on DNP) in a separate "Props" section + chip; props NEVER enter the budget record, P&L, avg CLV or any governor. Nightly workflow commits `state/prop_log/`.
  - ⚠️ **PLAYER NAMES: every cross-feed join goes through `src/data/player_names.py`** (`name_key`, `resolve(name, pool)`, `same_player`). Folds accents, case, periods/apostrophes, hyphens, Jr/Sr/II/III/IV/V; then tiers exact → same surname+initial (unique) → unique surname with resembling first name (Egor/Yegor) → clearly-best fuzzy. Ambiguous = None, never a guess (Jalen/Jaylin Williams). Selector resolves against the TWO rosters in that game (`player_logs.resolve_player`) and logs every unmatched name as a WARNING; the grader resolves against the box score (`_box_target`). Dec 2 2026: the bare-`.lower()` join had dropped 9 players on one slate (Dončić, Jokić, Christian Anderson Jr., J.J. Moser, Thomas↔Tommy Novak ...), and the old grader's any-shared-surname match graded Kyshawn George on Paul George's box score.
  - ⚠️ **Rung grading:** Yes wins at `actual >= rung`, No at `actual < rung`. The legacy
    `actual > line` was off by one on every rung and inverted for No.
  - ⚠️ **`_prop_key` in `manager.py` is `player|prop_type|side|rung`.** As `player|prop_type` it let a
    re-run refresh one ladder bet with another bet's numbers.
  - ⚠️ **PROP CANDIDATE LOG + MATCHUP FEATURES (Dec 2 2026, LOG-ONLY).** `select_props` →
    `_stamp_and_log` stamps `src/models/prop_matchup.py` features on EVERY scored candidate (made and
    rejected) and writes `state/prop_log/YYYY-MM-DD.json` (DAILY shards, ~1.2 MB/night); `main.py`
    grades it each morning via `prop_log.settle` using the card's own grader. SEPARATE from the shadow
    log on purpose (must never teach calibration). Option A (`adj_*`, binomial-thinned recount) and
    Option B (`flag`) are computed but select NOTHING until checkpoint `prop_matchup_features`
    (2027-01-20). The PWA prop card SHOWS both as information (`prop-matchup` row: 🟢/⚪/🔴 chip + "Margin over the line" row (median, last-5 median, on-the-line wins; `_margins()`) +
    "Matchup-adjusted N%"; reasons + multiplier parts in the dropdown) since Dec 2. When adding a prop input, add it to `prop_matchup._features` — same maintenance rule
    as the decision log. `PlayerLog.games` carries per-game opponent/venue/score/minutes/`date_et`.
    Opponent factors come from **league-wide, current-season** logs (`player_logs.league_logs`, parallel,
    ~35s/sport) and are split by **position group** (`POSITION_GROUPS`); the position factor drives
    Option A + the flag (`opp_factor_used`), the general one is still logged. ⚠️ Slate-only factors
    were noise (STL read −31% points slate-only vs +7% league-wide) — never go back to them.
    Shrinkage is in **events × stat dispersion** (not games) and the opponent votes only when
    |z| ≥ 2; the position split drives only when its own z clears 2, else the team number does.
  - Measured: edges are consistent with noise (sd ~9pp, ~20% clear +3pp by chance). Verdict from the
    Props vs Market tile — checkpoint `props_hit_rate_selection`, 2027-02-15. Don't retune before then.
  - Full wiring + "how to add props to a sport": project memory "🎯 PROPS v2".
- ⚠️ **Kalshi routing bypasses `fetch_games`, so its SIDE EFFECTS are lost.** MLB's is the only one
  that matters: the StatsAPI merge (probable pitchers, venue, team ids) and the `_last_schedule`
  stash `fetch_context` reads. Modules may expose `enrich_kalshi_games(games, today)` and the
  routing layer calls it — duck-typed, never a per-sport branch. (MLB props no longer depend on
  `get_batter_props_stats` — the hit-rate selector reads ESPN game logs instead.)
- **(Historical, kept because the mistake is instructive) Player props were DARK, not impossible.** ⚠️ I claimed Kalshi has no player markets when the
  switch shipped — that was wrong, and verified wrong on live data the same day. Kalshi lists **all
  eleven** markets we model, two-sided and liquid: `KXNBAPTS/REB/AST/STL/BLK/3PT` and
  `KXMLBKS/HIT/TB/HR/HRR`. Oct 27 2026 sample: 734 NBA contracts across 4 games, **75% quoted inside
  the 10c spread filter** (points 91%, rebounds 80%, assists 83%, threes 72%; steals 28% and blocks
  23% are genuinely thin), ~44 players per market. All 5 MLB prop series quoted on the live game.
  Props simply are not WIRED to Kalshi yet — `fetch_props()` still calls the Odds API, so they went
  dark with the subscription. They have never carried money (verified: zero prop rows in the shadow
  log, zero in every picks file), so nothing is at risk either way.
  - Two structural differences to handle when wiring them: Kalshi quotes **ladder rungs** ("25+",
    i.e. Over 24.5) rather than a book's half-point Over/Under, and the **MLB prop ticker carries a
    time segment** (`KXMLBHRR-26OCT272000MILTB`) that the NBA tickers do not
    (`KXNBAPTS-26OCT27BKNBOS`). `yes_sub_title` gives `"Jayson Tatum: 25+"` for player mapping.
- The props error path in `main.py` is guarded by `_price_src == "oddsapi"` — without that guard
  every Kalshi slate would report a phantom "props unavailable" every single day.
- Checkpoint: `kalshi_as_primary_price_source`, evaluate after Dec 15 2026.

## CLV system (June 2026) — closing-line value capture + governor

⚠️ **Since Aug 25 2026 the PRIMARY feed is Kalshi, not the Odds API** — Kalshi *is* Robinhood's book, so it measures the market we actually trade in, and it is free and keyless. Kalshi values live in their own `kalshi_*` fields (`kalshi_prob_at_pick` / `kalshi_prob_at_close` / `kalshi_clv`); the Odds API fields are untouched and the paid job is off by default. **Never mix the two ends of one measurement** — a sportsbook open against a Kalshi close folds the venue difference into the signal.

CLV = `market_prob_at_close − market_prob_at_first_pick` (positive = beat the close). The fastest reliable skill signal: ~50 graded picks per (sport, market) gives a verdict win/loss needs 500+ for. **Set and forget — do not work around it manually.**

| Concept | Where | Quick reference |
|---|---|---|
| Capture | `src/data/closing_lines.py` | `update_shadow_log_clv(max_credits, lookback_days/since)` — scans shadow log for entries missing `market_prob_at_close`, fetches Odds API **historical** snapshots at each game's commence_time (10 credits/market/region; one snapshot covers a whole sport wave), stamps `clv`. Self-healing + idempotent; `clv_fetch_attempts` capped at 3. |
| Nightly run | `results_snapshot.py` (+ workflow) | Capture runs inside the snapshot the debrief routine dispatches; each resolved pick carries `clv`/`clv_pct`. Workflow needs `ODDS_API_KEY` secret and commits `state/shadow_log/`. |
| Morning self-heal | `main.py` (before cap auto-adjust) | 400-credit budget, 7-day lookback — repairs failed nights. Late data, never lost data. |
| Governor | `src/state/clv_governor.py` + `_clv_gate_safe()` in `main.py` | Phase 0 (n<30) observe → Phase 1 (30–49) gate avg ≤ −2% → Phase 2 (≥50) gate avg ≤ −1%. Gates BUDGET routing only — display/watchlist/shadow log untouched, so markets recover automatically. Fail-open everywhere. First gate fired Jun 11 2026: MLB Total (−2.28% over 37). |
| Panels | classic `#sec-clv` + PWA Analytics `sect-clv` | Both read `state/clv_state.json` via `_load_clv_panel()` in `generator.py`. |

**Consistency rule:** closing probs use the SAME no-vig consensus math as the morning pipeline. Never source closing lines from web search or any other feed — apples-to-apples or the CLV signal is corrupted.

**Workflow commit pattern:** in any workflow that commits state, the order MUST be `git add` → `git commit` → `git pull --rebase` → `git push`. Pull-before-add fails with "unstaged changes" whenever the debrief routine commits concurrently (bit both new workflows on day one).

---

## Decision log (June 2026) — full candidate + feature archive

The "log everything so we can improve later" layer. `src/state/decision_log.py` + `state/decision_log/YYYY-MM.json`. **SEPARATE from the shadow log** (which feeds calibration/caps and must stay clean) — the decision log is a pure analysis archive that NEVER touches display or calibration. Month-sharded, idempotent (stable key `date|sport|game|market|side`), game-locked, exception-safe — same safety patterns as the shadow log.

Captures, for EVERY analyzed game, BOTH sides of EVERY market (made **and rejected**) + the model inputs behind each probability. This is what makes exhaustive CLV analysis possible: measuring CLV/outcome for picks the model REJECTED, segmented by any input.

| Concept | Where | Quick reference |
|---|---|---|
| Capture | `edge_finder._stamp_decision(game, min_edge, features, markets, recs)` | Called before `return recs` in every analyzer. `markets` = 6-tuples `(market_type, side, model_prob_POST, model_prob_RAW, market_prob, line)`. Stamps `game["_decision"]={"features":{...},"candidates":[...]}`. |
| Record | `main.py` loop → `decision_log.record_candidates(...)` | Per analyzed game; preserves `market_prob_at_first_pick` across re-runs. |
| Candidate CLV | `closing_lines.update_decision_log_clv()` | Mirrors `update_shadow_log_clv` over the decision log. `_SNAPSHOT_CACHE` reuses the shadow pass's snapshots → overlapping waves cost 0 extra credits. Runs after the shadow CLV pass in `main.py` + `results_snapshot.py`. |
| Candidate outcomes | `decision_log.settle_decision_from_scores(today)` | Grades both sides from ESPN final scores. `_grade_candidate()` uses structured market/side/line; soccer ML draw = LOSS; soccer uses 90-min score. IPL skipped (no reliable historical score). Wired in `main.py` after shadow settlement. |
| Row schema | `state/decision_log/*.json` | market_prob (open/last/close), model_prob (post-cap), model_prob_raw (pre-cap, both sides), edge, raw_edge, made, line, final_confidence_label (made only), clv, outcome, + features dict. |

**⚠️ MAINTENANCE RULE — part of "done" for ANY model change:** whenever you add or change a model input/variable/signal for any sport or bet type, ALSO add it to that sport's `_stamp_decision(...)` `features` dict. Any NEW market/bet type must be added to that sport's `candidates` list (both sides) INCLUDING its pre-cap raw prob as the 4th tuple element. Skip this and the input/market becomes permanently invisible to future analysis (no backfill possible — a feature only has history from the day it's wired in). Decision-log data starts Jun 13 2026; nothing before exists.

**Re-run safety:** stable keys mean every mode (reset / code-only / full re-run) UPDATES rows, never duplicates. `code_only` returns before any analysis → touches neither log. `reset_state` deletes only `state/picks_TODAY.json` (not the logs). `market_prob_at_first_pick` is preserved across all re-runs, and started games are frozen (game-lock + the odds API dropping them), so the at-pick-time snapshot is never corrupted.

---

## Calibrated sizing + game types + soccer knockouts (June 2026)

- **Calibrated Kelly sizing** — `_resize_with_calibrated_probs()` in `main.py` (runs right after `_recalibrate_confidence`): Kelly stakes are recomputed on `market_prob + effective_edge` (the calibration-corrected belief), stamped as `rec.model_prob_calibrated`. Parlay legs use it too (`parlay_builder.py`). Phase 0 = byte-identical sizing. Watchlist zero-sizing recs untouched. Budget routing additionally requires `sizing.num_contracts > 0` (mirrors analyzer creation gate). Cards still DISPLAY the raw model prob — only stakes change.
- **Per-game season types** — `src/data/game_types.py` stamps `season_game_type` (`exhibition`/`regular`/`play_in`/`postseason`/`superbowl`) onto game dicts from ESPN's per-event `season.type` (verified: 1 pre, 2 regular, 3 post, 5 play-in; Super Bowl via competition notes headline). Wired in `main.py` loop after `fetch_games`; exhibition games are SKIPPED entirely. Analyzers use `_game_playoff(game, _is_x_playoff)` — per-game flag with the legacy calendar windows as FALLBACK (do not delete them). Super Bowl zeroes NFL home advantage. `rec.game_type` flows into shadow log entries (`game_type` field) so CLV/calibration can segment by type — finer play-in/round distinctions wait for that data. IPL/WC keep their existing date-based stage logic.
- **Soccer 90-minute settlement** — `_soccer_90min_scores()` in `outcome_checker.py`, applied to MLS/WC in `_fetch_watchlist_final_scores` AND `results_snapshot._fetch_events`: knockout games decided in ET/pens are graded on the 90-minute score (sum of the first two half linescores). If a game went past regulation and halves are unavailable → pick stays PENDING (never grade against the post-ET final). WC knockouts start Jun 28 2026; same code covers MLS Cup playoffs in November.

---

## Critical rules

- **⚠️ HARDCODED SPORT LISTS ARE THE #1 RECURRING BUG.** Five broke in one week (Sep 2026): the `ESPN` map and `SCOREBOARD_SOURCES` in `_report_js.html`, the per-sport settle blocks and `load_watchlist_performance` tuple in `outcome_checker.py`, and `MAIN_SPORTS` in `shadow_log.py`. **Every one failed silently** — a sport that is never polled, settled, or counted looks exactly like a sport with no games. All five are now DERIVED; keep them that way. **Treat any literal set/tuple of sport names as a bug until proven otherwise, and grep for CONSUMERS, not just maps** — adding a key that nothing reads fixes nothing.
- **⚠️ VERIFY ON LIVE DATA, NOT BY READING CODE.** Three fixes in Sep 2026 looked correct in the diff and were wrong in production. The CFB logo fix was caught only by loading the page and counting `<img>` elements; the NFL settlement gap only by querying the shadow log. A passing diff is not evidence — check the artefact. (Corollary from Aug 26: verifying a module in isolation does not verify its call site.)
- **Bankroll = `BANKROLL_RESET_AMOUNT` + P&L since `BANKROLL_RESET_DATE`** (`src/config/base.py`; user reset it to $100 on Dec 2 2026 after it had sat at the $10 floor, where no stake bought a contract and the card was empty). `bankroll.ledger_bankroll()` is the one formula (morning reconcile + health drift check). A reset = change those two constants — editing `state/bankroll.json` alone is undone next morning.
- **Parlays size off the rolling bankroll** (`main._rolling_bankroll()`); `build_parlays(singles, bankroll)` and `parlay_kelly(..., budget)` have NO default on purpose — the old `DAILY_BUDGET` default sized every parlay as if the bankroll were $100 (fixed Dec 1 2026).
- **Spreads must be HALF-POINT** — Kalshi/Robinhood contracts are binary, so no whole-number line exists. `half_point_line()` in `edge_finder.py` snaps and **reprices both sides**. ⚠️ A half point is not necessarily a *listed* point: NFL has no 8.5/12.5/15.5 rung, so an unbuyable line can still reach the card (it warns). Grading uses our stored line, so an unbuyable line can log a result that does not match what the user actually bet.
- `report.html` is ~3100 lines. Always use `offset` and `limit` when reading it — never read the whole file.
- The `today` parameter in sport modules is always a **string** `"YYYY-MM-DD"`. Stats functions need `datetime.date` — always convert with `date.fromisoformat(today)` inside the module.
- Never change main.py's analysis loop to add per-sport special cases — add a capability flag to the registry instead.
- `morning_singles_display` and `morning_{slug}_display` are **write-once** — never update them on subsequent runs.
- IPL game count is set by the pending file, not the odds API. After the IPL pending section, `game_counts["ipl"]` is synced explicitly.
- Watchlist tile (`wl-tile-IPL` etc.) `data-hist-won/lost` already includes **all** settled picks including today's. The JS `updateWatchlistTiles()` skips cards with `data-espn-done="1"` (server-settled) to avoid double-counting. Only live ESPN-polled resolutions (new results during the user's session) increment the tile beyond the baseline.
- `load_watchlist_performance()` dedup key is `(date, game, pick)` — three picks on the same game (ML + spread + total) all count separately. Do not change it to `(date, game)`.
- **Model-change protocol (Jul 2026):** any model constant/input/signal change ALSO requires (1) a pre-registered entry in `tools/analysis/checkpoints.json` with explicit pass/fail rules + evaluation date, (2) updating the `LIVE` dict in `tools/analysis/backtest.py` (the sync test fails otherwise), and (3) the decision-log feature stamping per the existing maintenance rule. Backtests/analyses always go through `tools/analysis/backtest.py` — never rebuild the methodology in scratchpads.
- **⚠️ MLB FULL-GAME HAS NO EXPLOITABLE EDGE (proven Aug 4 2026 — read before proposing model "improvements").** Five independent tests agree: budget CLV −0.65% (n=212); features worsen out-of-sample log-loss; when we disagree with the market the market is right and our error GROWS with our claimed edge; 28-segment pattern search found zero robust winners; and no sizing scheme helps because **nothing we log separates our winners from losers** (HIGH-confidence picks lose MORE — the label is inverted). Do NOT propose new constants/patterns/sizing for MLB full-game — that question is closed. New markets (F5, Liga MX, NFL) must each pass `market_test.py` + CLV ≥ 0 + positive ROI in both halves of a time split BEFORE real money; use `BUDGET_EXCLUDED_MARKETS` to keep them display-and-log-only meanwhile. Full detail: the Aug 4 entries in the calibration-audit memory.
- **⚠️ NOTIFICATION PIPELINE (Jul 2026) — fragile, breaks silently.** Before touching ANYTHING notification-related (worker.js, results_snapshot.yml notify step, notify_debrief.yml, health_report.yml notify step, KV keys), read the "🔔 NOTIFICATION PIPELINE — CANONICAL REFERENCE" section in the project memory file. Non-negotiables: (1) workflow GITHUB_TOKEN pushes DON'T trigger other workflows — `results_snapshot.yml` must keep sending its own notification (notify_debrief.yml only covers human/PAT pushes); (2) one notification/day via the `debrief_notify:{Pacific-date}` KV key — both writers check-then-write (dedupe); local docs republishes consume the day's slot unless notify_debrief is temporarily disabled; (3) the worker's EARLY debrief block must stay BEFORE the `picks:{date}` gate in `runCron()`; (4) worker deploys need the CF token to have Workers Scripts:Edit + KV:Edit AND `account_id` pinned in wrangler.toml — a failed deploy means worker code changes are silently NOT live; (5) nightly trigger is EXTERNAL (cron-job.org 10:46pm PT → workflow_dispatch); GitHub's own crons are delayed ~2-3h and serve only as backup sweeps.
