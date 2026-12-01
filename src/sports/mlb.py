"""
MLB sport module — implements the Sport protocol.

MLB has more per-game data enrichment than other sports:
  • Schedule data (pitcher IDs, venue, team IDs) is stamped onto Odds API
    game dicts inside fetch_games().
  • Umpire assignment and weather are resolved per-game inside analyze_games().
  • Pitcher stats are fetched inside analyze_games() and collected in
    context["pitcher_stats_map"] so the props analyzer can use them afterward
    without a second network round-trip.

This is a thin adapter — no analysis logic lives here.
"""

from __future__ import annotations

import logging
from typing import Any

from src.sports.base import Sport, SportCapabilities  # noqa: F401
from src.sports.registry import REGISTRY

logger = logging.getLogger(__name__)

_ENTRY = REGISTRY["mlb"]


class MLBModule:
    """Sport adapter for the MLB."""

    key:   str               = _ENTRY.key
    label: str               = _ENTRY.label
    caps:  SportCapabilities = _ENTRY.caps

    # ------------------------------------------------------------------
    # Data fetching
    # ------------------------------------------------------------------

    def fetch_games(self, today: str) -> list[dict[str, Any]]:
        """
        Fetch MLB odds + player prop lines, then enrich each game dict with
        schedule data (pitcher IDs, venue, team IDs, game_pk).

        Returns enriched game dicts ready for analyze_games().
        """
        from datetime import date as _date
        from src.data.odds_client import get_game_odds, fetch_player_props, get_last_api_error
        from src.data.mlb_stats import get_todays_games
        from src.config import MLB_SPORT

        today_date = _date.fromisoformat(today)   # get_todays_games needs a date object
        games = get_game_odds(MLB_SPORT)

        # First-5-innings markets come from a SEPARATE per-event endpoint (the
        # bulk one rejects them — see fetch_f5_markets). Fully isolated: any
        # failure leaves `games` untouched and the main card unaffected.
        try:
            from src.data.odds_client import fetch_f5_markets
            fetch_f5_markets(MLB_SPORT, games)
        except Exception as _f5err:
            logger.warning(f"F5 odds fetch skipped (non-fatal): {_f5err}")

        for g in games:
            try:
                g["player_props"] = fetch_player_props(g["game_id"], MLB_SPORT)
            except Exception as e:
                logger.warning(f"MLB player props fetch failed ({g.get('home_team')}): {e}")
                g["player_props"] = {}

        if not games:
            err = get_last_api_error()
            if err:
                logger.error(f"MLB odds unavailable: {err}")
            else:
                logger.info(f"No MLB odds available today")

        # Enrich odds games with schedule data (pitcher IDs, venue, team IDs)
        self._enrich_with_schedule(games, today_date)
        return games

    def enrich_kalshi_games(self, games: list[dict[str, Any]], today: str) -> None:
        """Add the MLB-only fields a Kalshi-priced slate cannot carry.

        ⚠️ Kalshi routing bypasses fetch_games entirely, and MLB's fetch_games
        is the only one with SIDE EFFECTS the rest of the sport depends on: the
        MLB StatsAPI merge (probable pitchers, venue, team ids) and the
        `_last_schedule` stash that fetch_context reads. Without this hook MLB
        props silently produce nothing — verified Oct 27 2026: 12 players were
        priced from Kalshi and zero picks came out, because every batter path
        needs a probable pitcher. The schedule source is free and keyless, so
        nothing here depends on the cancelled subscription.
        """
        from datetime import date
        self._enrich_with_schedule(games, date.fromisoformat(today))

    def _enrich_with_schedule(self, games: list[dict[str, Any]], today_date) -> None:
        from src.data.mlb_stats import get_todays_games
        schedule = get_todays_games(today_date)
        schedule_map = {g["home_team"]: g for g in schedule}
        schedule_map.update({g["away_team"]: g for g in schedule})

        for game in games:
            sched = schedule_map.get(game["home_team"]) or schedule_map.get(game["away_team"])
            if sched:
                game.update({
                    "home_pitcher_id":   sched.get("home_pitcher_id"),
                    "home_pitcher_name": sched.get("home_pitcher_name", "TBD"),
                    "away_pitcher_id":   sched.get("away_pitcher_id"),
                    "away_pitcher_name": sched.get("away_pitcher_name", "TBD"),
                    "venue":             sched.get("venue", ""),
                    "home_team_id":      sched.get("home_team_id"),
                    "away_team_id":      sched.get("away_team_id"),
                    "game_pk":           sched.get("game_pk"),
                })
                # Back-stamp commence_time onto schedule game (used by props lock badge)
                sched["commence_time"] = game.get("commence_time", "")
                sched["player_props"]  = game.get("player_props", {})

        # Stash schedule on the module for fetch_context() to pick up
        self._last_schedule = schedule

    def fetch_context(self, today: str, games: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Fetch MLB injuries and umpire assignments.

        Also carries the schedule (set by fetch_games) so props_analyzer can
        use it after analyze_games().  Initialises pitcher_stats_map as an
        empty dict; analyze_games() populates it as a side-effect.
        """
        from datetime import date as _date
        from src.data.injuries import get_mlb_injuries
        from src.data.umpire import get_home_plate_umpires, get_umpire_tendency

        today_date = _date.fromisoformat(today)   # get_home_plate_umpires needs a date object

        ctx: dict[str, Any] = {
            "injuries":          {},
            "umpire_map":        {},
            "schedule":          getattr(self, "_last_schedule", []),
            "pitcher_stats_map": {},   # populated by analyze_games()
            "today_date":        today_date,  # date object needed by get_team_schedule_load
            "team_records":      {},   # {team_id: {wins, losses}} — populated below
        }

        try:
            from src.data.mlb_stats import get_mlb_team_records
            ctx["team_records"] = get_mlb_team_records()
        except Exception as e:
            logger.warning(f"MLB standings unavailable: {e}")

        try:
            ctx["injuries"] = get_mlb_injuries()
        except Exception as e:
            logger.warning(f"MLB injuries unavailable: {e}")

        try:
            ctx["umpire_map"] = get_home_plate_umpires(today_date)
        except Exception as e:
            logger.warning(f"MLB umpire fetch failed: {e}")

        # Stamp umpire k_factor onto every odds game dict now so edge_finder has it
        umpire_map    = ctx["umpire_map"]
        get_tendency  = get_umpire_tendency
        for game in games:
            game_pk              = game.get("game_pk")
            ump_name             = umpire_map.get(game_pk, "")
            ump_tendency         = get_tendency(ump_name)
            game["umpire_name"]  = ump_name
            game["umpire_k_factor"] = ump_tendency.get("k_factor", 1.0)

        # Stamp umpire data onto schedule games too (used by props_analyzer)
        for sg in ctx["schedule"]:
            gpk = sg.get("game_pk")
            ump = umpire_map.get(gpk, "")
            sg["umpire_name"]     = ump
            sg["umpire_k_factor"] = get_tendency(ump).get("k_factor", 1.0)

        ctx["get_umpire_tendency"] = get_tendency   # pass through for analyze_games
        return ctx

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------

    def analyze_games(
        self,
        games: list[dict[str, Any]],
        context: dict[str, Any],
        *,
        min_edge: float = 0.0,
    ) -> list[Any]:
        """
        Run the MLB edge-finding model over every game.

        Fetches pitcher stats, batting, bullpen, and weather per-game.
        Populates context["pitcher_stats_map"] as a side-effect so the
        props analyzer can use pitcher stats without a second API round-trip.
        """
        from src.data.mlb_stats import (
            get_pitcher_stats, get_pitcher_recent_stats,
            get_team_batting_stats, get_bullpen_stats, get_team_schedule_load,
            get_pitcher_hand, get_team_splits_vs_hand,
            get_team_recent_batting, get_injury_value_mults,
        )
        from src.data.umpire import get_umpire_tendency
        from src.data.weather import get_game_weather
        from src.models.edge_finder import analyze_mlb_game, analyze_mlb_f5_game

        from datetime import date as _date
        injuries          = context.get("injuries", {})
        pitcher_stats_map = context.setdefault("pitcher_stats_map", {})
        get_tendency      = context.get("get_umpire_tendency", get_umpire_tendency)
        today_date        = context.get("today_date", _date.today())
        team_records      = context.get("team_records", {})

        results: list[Any] = []

        for game in games:
            home = game["home_team"]
            away = game["away_team"]

            # Value-weight injuries: stamp each injured hitter's value_mult (star
            # vs depth) onto the injury dict so injury_adjustment docks more for a
            # Judge/Ohtani than a bench bat at the same position. Unmatched players
            # (pitchers, name mismatch) keep value_mult=1.0 = prior behaviour.
            try:
                for _side, _tid in ((home, game.get("home_team_id")),
                                    (away, game.get("away_team_id"))):
                    _inj_list = injuries.get(_side, [])
                    if _inj_list and _tid:
                        _names = [i.get("player") for i in _inj_list if i.get("player")]
                        _mults = get_injury_value_mults(_tid, _names)
                        for _i in _inj_list:
                            _i["value_mult"] = _mults.get(_i.get("player"), 1.0)
            except Exception as _e_iv:
                logger.debug(f"Injury value-weighting failed ({home}/{away}): {_e_iv}")

            # Weather (cached by city — no duplicate API calls for same park)
            try:
                wx = get_game_weather(game.get("venue", ""), game.get("commence_time", ""))
            except Exception as e:
                logger.debug(f"Weather fetch failed ({game.get('venue', '')}): {e}")
                wx = {}

            try:
                hp_stats = get_pitcher_stats(game.get("home_pitcher_id"))
                ap_stats = get_pitcher_stats(game.get("away_pitcher_id"))

                hp_recent = get_pitcher_recent_stats(game.get("home_pitcher_id"))
                ap_recent = get_pitcher_recent_stats(game.get("away_pitcher_id"))
                if hp_recent:
                    hp_stats = {**hp_stats, **hp_recent}
                if ap_recent:
                    ap_stats = {**ap_stats, **ap_recent}

                home_bat  = get_team_batting_stats(game.get("home_team_id"))
                away_bat  = get_team_batting_stats(game.get("away_team_id"))
                home_bp   = get_bullpen_stats(game.get("home_team_id"))
                away_bp   = get_bullpen_stats(game.get("away_team_id"))

                # Merge recent form into batting dicts (recent_rpg, recent_wins, recent_games)
                home_recent = get_team_recent_batting(game.get("home_team_id"), today_date)
                away_recent = get_team_recent_batting(game.get("away_team_id"), today_date)
                if home_recent:
                    home_bat = {**home_bat, **home_recent}
                if away_recent:
                    away_bat = {**away_bat, **away_recent}

                # Platoon splits: each lineup's OPS vs the OPPOSING starter's hand.
                # home_off_split = home batters vs the away starter's throwing hand.
                home_hand = get_pitcher_hand(game.get("home_pitcher_id"))
                away_hand = get_pitcher_hand(game.get("away_pitcher_id"))
                home_splits = get_team_splits_vs_hand(game.get("home_team_id"))
                away_splits = get_team_splits_vs_hand(game.get("away_team_id"))
                home_off_split = (
                    {**home_splits[away_hand], "vs_hand": away_hand}
                    if away_hand and away_hand in home_splits else None
                )
                away_off_split = (
                    {**away_splits[home_hand], "vs_hand": home_hand}
                    if home_hand and home_hand in away_splits else None
                )
                # Stamp each starter's throwing hand onto its stats so the card's
                # pitcher line can show R/L — lets you corroborate the platoon split
                # is computed vs the correct hand. Guarded so it doesn't make an
                # empty (stats-unavailable) dict look populated.
                if hp_stats and home_hand:
                    hp_stats["hand"] = home_hand
                if ap_stats and away_hand:
                    ap_stats["hand"] = away_hand
                home_load = get_team_schedule_load(game.get("home_team_id"), today_date)
                away_load = get_team_schedule_load(game.get("away_team_id"), today_date)

                # Collect pitcher stats for props_analyzer
                if game.get("home_pitcher_name"):
                    pitcher_stats_map[game["home_pitcher_name"]] = hp_stats
                if game.get("away_pitcher_name"):
                    pitcher_stats_map[game["away_pitcher_name"]] = ap_stats

                ump_tendency = get_tendency(game.get("umpire_name", ""))

                home_record = team_records.get(game.get("home_team_id")) or {}
                away_record = team_records.get(game.get("away_team_id")) or {}

                recs = analyze_mlb_game(
                    game, hp_stats, ap_stats, home_bat, away_bat,
                    home_bp, away_bp, injuries,
                    home_schedule_load=home_load,
                    away_schedule_load=away_load,
                    umpire_tendency=ump_tendency,
                    weather=wx,
                    home_season_stats=home_record,
                    away_season_stats=away_record,
                    home_off_split=home_off_split,
                    away_off_split=away_off_split,
                    min_edge=min_edge,
                )
                results.extend(recs)

                # First-5-innings suite (watchlist-only, Aug 2026). Separate
                # analyzer: starters only, no bullpen — the input this model has
                # the most depth on, in a thinner market. Never blocks the
                # full-game recs if it fails.
                try:
                    f5_ctx = {"season_stats": {
                        game["home_team"]: {"ops": (home_bat or {}).get("ops")},
                        game["away_team"]: {"ops": (away_bat or {}).get("ops")},
                    }}
                    results.extend(
                        analyze_mlb_f5_game(game, hp_stats, ap_stats, f5_ctx, min_edge=min_edge)
                    )
                except Exception as _f5e:
                    logger.warning(f"MLB F5 analysis skipped ({home} vs {away}): {_f5e}")

            except Exception as e:
                logger.error(f"MLB game analysis error ({home} vs {away}): {e}")

        # Propagate model totals to schedule games (used by props_analyzer)
        odds_by_matchup = {(g["home_team"], g["away_team"]): g for g in games}
        for sg in context.get("schedule", []):
            og = odds_by_matchup.get((sg.get("home_team"), sg.get("away_team")))
            if og:
                sg["model_total"]  = og.get("model_total")
                sg["market_total"] = og.get("market_total")

        return results

    # ------------------------------------------------------------------
    # Props
    # ------------------------------------------------------------------

    def fetch_props(
        self,
        games: list[dict[str, Any]],
        context: dict[str, Any],
        *,
        min_edge: float = 0.0,
    ) -> list[Any]:
        """Return MLB player-prop picks, selected by hit rate vs the Kalshi rung.

        Replaces the projection model as the SELECTOR (Dec 1 2026). See
        src/models/prop_hit_rate.py for the method and for the measured reason
        props stay display-and-log-only.

        ⚠️ Takes `games`, NOT context["schedule"]. The old projection path read
        the StatsAPI schedule because it needed probable pitchers and batter
        splits; the hit-rate path needs the Kalshi game codes, which only
        `games` carries. That also routes around the bug that kept MLB props at
        zero — `get_batter_props_stats` returning empty for correct names — since
        the sample now comes from ESPN game logs instead.

        ⚠️ MLB's game-log columns in player_logs.STAT_COLUMNS are NOT live
        verified: every MLB prop series was out of season when this shipped.
        They fail closed (no props) rather than inventing a hit rate, but
        re-verify against a live log on the first day of the season.
        """
        from src.config import MAX_PROPS_PER_SPORT
        from src.models.prop_hit_rate import select_props
        return select_props("MLB", games, max_picks=MAX_PROPS_PER_SPORT,
                            min_edge=min_edge)

    # ------------------------------------------------------------------
    # Settlement
    # ------------------------------------------------------------------

    def settle(self, today: str) -> int:
        """
        Settle yesterday's MLB picks.

        See NBAModule.settle() — centralised settler handles all budget
        sports together.  Phase 3 will break this apart per-sport.
        """
        return 0


# Module-level singleton
mlb = MLBModule()
