"""
Player prop analysis powered by Odds API market lines.
Each prop generates a model projection, compares to the actual book line,
and calculates edge% exactly like the main picks model.

Distributions:
  Normal  — Points, Rebounds, Assists, Threes, Strikeouts, Hits, Total Bases, HRR
  Poisson — Steals, Blocks, Home Runs (discrete low-count events)
"""
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from scipy.stats import norm as _norm, poisson as _poisson

from src.models.edge_finder import (
    _is_nba_playoff, _is_mlb_playoff,
    _apply_credibility_cap_dispatched, _cred_cap,
    NBA_CRED_CAP, MLB_CRED_CAP,
)
from src.config import MLB_PLAYOFF_STARTER_IP

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass
class PropPick:
    sport:         str
    player:        str
    team:          str
    opponent:      str
    prop_type:     str
    model_line:    float   # model's projected stat
    market_line:   float   # Odds API line (e.g. 22.5)
    market_prob:   float   # no-vig consensus P(over)
    model_prob:    float   # model P(over market_line)
    edge:          float   # model_prob - market_prob
    odds_display:  str     # with-vig implied % from preferred book
    book:          str     # e.g. "draftkings"
    confidence:    str     # "HIGH" or "MEDIUM"
    note:          str
    model_margin:  float       = 0.0
    signals:       List[str]   = field(default_factory=list)
    research:      List[str]   = field(default_factory=list)
    commence_time: str         = ""
    model_prob_raw:        Optional[float] = None   # pre-cap model probability
    credibility_cap_fired: bool            = False  # credibility cap fired
    bet_type:              str             = "Prop" # shadow log bet_type field

    # ── Hit-rate selector fields (Dec 1 2026) ───────────────────────────────
    # Populated by src/models/prop_hit_rate.py, which selects on historical
    # frequency at the exact Kalshi rung instead of a projection. They are
    # Optional so the legacy projection path (which still runs, logged
    # alongside for comparison) constructs PropPick unchanged.
    #
    # ⚠️ `market_line` carries the RUNG (e.g. 25 for "25+"), not a
    # sportsbook half-point line, when `side` is set. The two estimators are
    # kept separately on purpose: `hit_rate` is the raw h/n, `model_prob` is
    # the add-one-miss estimate h/(n+1), and `conservative_prob` is the
    # lower bound that the ranking actually uses. Logging all three is what
    # lets us later ask WHICH of them, if any, beat the price.
    side:              Optional[str]   = None   # "Yes" | "No" on the rung
    hit_count:         Optional[int]   = None   # h
    games_played:      Optional[int]   = None   # n
    hit_rate:          Optional[float] = None   # h / n
    conservative_prob: Optional[float] = None   # Wilson lower bound, z=1
    growth:            Optional[float] = None   # Kelly growth G — the RANK key
    price:             Optional[float] = None   # Kalshi ask actually payable
    mid_price:         Optional[float] = None   # book mid, for CLV-style work
    last_game_counted: Optional[str]   = None   # freshness audit trail
    seasons_blended:   int             = 1      # 2 when last season was added
    # Matchup features (Dec 2 2026) — LOGGED, not used to select. See
    # src/models/prop_matchup.py. Includes the Option A adjusted record and
    # the Option B flag so the card can show them once a checkpoint passes.
    matchup:           Dict[str, Any]  = field(default_factory=dict)
    # logged, NEVER used to select — see kalshi_props.fetch_prop_ladder
    depth:             Optional[float] = None
    volume:            Optional[float] = None
    open_interest:     Optional[float] = None
    jersey:            Optional[str]   = None   # ESPN roster, card display only
    role:              Optional[str]   = None   # Starter/Bench/Backup, card display only
    game_note:         str             = ""     # "NBA Cup - Semifinals · knockout", card display only
    position:          Optional[str]   = None   # ESPN roster abbreviation (F, G, LW, WR ...), card display only


# ---------------------------------------------------------------------------
# Probability helpers
# ---------------------------------------------------------------------------

_POISSON_PROPS = {"Steals Over", "Blocks Over", "Home Runs Over"}

_SIGMA_COEF = {
    "Points Over":      0.38,
    "Rebounds Over":    0.45,
    "Assists Over":     0.45,
    "Threes Over":      0.70,
    "Strikeouts Over":  0.35,
    "Hits Over":        0.55,
    "Total Bases Over": 0.55,
    "HRR Over":         0.45,
}
_SIGMA_MIN = {
    "Points Over":      4.0,
    "Rebounds Over":    2.0,
    "Assists Over":     1.5,
    "Threes Over":      0.8,
    "Strikeouts Over":  1.5,
    "Hits Over":        0.5,
    "Total Bases Over": 0.8,
    "HRR Over":         1.0,
}

HIGH_PROP_EDGE = 0.08
MIN_PROP_EDGE  = 0.04


def _cover_prob(prop_type: str, model_line: float, market_line: float) -> float:
    """P(actual stat > market_line) given model projects model_line."""
    if prop_type in _POISSON_PROPS:
        k   = int(market_line)       # Over 0.5 → k=0, Over 1.5 → k=1
        lam = max(0.01, model_line)
        return float(1 - _poisson.cdf(k, lam))
    # Same sigma the shrink uses — see _sigma_for. Two copies of this
    # expression would let the cover prob and the shrink drift apart silently.
    return float(1 - _norm.cdf(market_line, model_line,
                               _sigma_for(prop_type, model_line)))


# ---------------------------------------------------------------------------
# Small-sample shrinkage — ⚠️ READ BEFORE LOOSENING
# ---------------------------------------------------------------------------
# Props wired to Kalshi on Oct 27 2026 produced 50 picks with a MEDIAN edge of
# +14.0%, maxing out at the +15% credibility cap, with 48 of 54 projections
# ABOVE the market. That is not signal, and the cause was measurable:
#
#   * median games played was ONE — the NBA season was six days old
#   * the Tier-1 stats source is ESPN's TOP-25 LEADERBOARD, so a thin sample is
#     also a SELECTED one: the players on it after one game are the ones who
#     had an outlying game, and we were reading that outlier as their average
#
# Toumani Camara projected 18.4 points against a 9.5 line; Zach LaVine 28.3
# against 19.5. Both off one game. This is the same defect the nba_warm_start
# checkpoint was opened for on the TEAM side (one preseason game gave net
# ratings of -34..+34 and a +15.0% edge with the cap firing) — players never
# got the equivalent treatment.
#
# The fix shrinks the projection toward the MARKET'S OWN implied mean with
# weight n/(n+PROP_SHRINK_K), and refuses to project at all below
# MIN_PROP_GAMES. Shrinking toward the market rather than toward a league
# average is deliberate: the market already prices minutes, role and injury
# risk, which is exactly what a season-average projection cannot see. A thin
# sample therefore yields ~zero edge and no pick, which is the honest outcome.
#
# Consequence to expect, and NOT a bug: NBA props stay quiet for the first few
# weeks of a season and warm up as samples build. MLB props are unaffected in
# mid-season because n is large.
MIN_PROP_GAMES = 4      # below this the sample cannot support a projection
PROP_SHRINK_K  = 12.0   # games at which the model carries half the weight


def _sigma_for(prop_type: str, model_line: float) -> float:
    """Per-game spread used by both the cover prob and the shrink."""
    coef = _SIGMA_COEF.get(prop_type, 0.40)
    return max(_SIGMA_MIN.get(prop_type, 2.0), model_line * coef)


def _market_implied_mean(prop_type: str, market_line: float,
                         market_prob: float, model_line: float) -> Optional[float]:
    """The mean the market's own price implies, under our distribution.

    market_prob = P(X > market_line), so inverting the normal CDF gives
    mean = line + sigma * z(market_prob). Uses our sigma on purpose: the point
    is to compare like with like, not to claim the market's true variance.
    """
    if not (0.0 < market_prob < 1.0):
        return None
    try:
        z = float(_norm.ppf(market_prob))
    except Exception:
        return None
    if z != z or abs(z) == float("inf"):
        return None
    return market_line + _sigma_for(prop_type, model_line) * z


def shrink_projection(prop_type: str, model_line: float, market_line: float,
                      market_prob: float, games: int) -> Optional[float]:
    """Model projection pulled toward the market by sample size.

    Returns None when the sample is too thin to project at all — the caller
    must skip the prop rather than fall back to the raw average.
    """
    try:
        n = int(games or 0)
    except (TypeError, ValueError):
        n = 0
    if n < MIN_PROP_GAMES:
        return None
    implied = _market_implied_mean(prop_type, market_line, market_prob, model_line)
    if implied is None:
        return model_line
    w = n / (n + PROP_SHRINK_K)
    return round(w * model_line + (1.0 - w) * implied, 2)


def _confidence(edge: float, model_line: float, market_line: float) -> str:
    if edge >= HIGH_PROP_EDGE and model_line > market_line:
        return "HIGH"
    return "MEDIUM"


# ---------------------------------------------------------------------------
# NBA stat projections
# ---------------------------------------------------------------------------

_NBA_LEAGUE_AVG = 115.0   # current season (~115-116 PPG; was stale at 112)
_NBA_B2B_FACTOR = 0.92


def _project_nba_stat(
    prop_type: str,
    pstats:    Dict,
    team_stats: Dict,
    opp_stats:  Dict,
    is_b2b:    bool,
    playoff:   bool,
    game_total_scale: float = 1.0,
) -> Optional[float]:
    if prop_type == "Points Over":
        base = pstats.get("pts", 0.0)
        min_base = 12.0 if playoff else 5.0
        if base < min_base:
            return None
        opp_def = opp_stats.get("def_rtg", _NBA_LEAGUE_AVG)
        adj = base * (opp_def / _NBA_LEAGUE_AVG)
        if playoff:
            if base >= 23:
                adj *= 1.05    # stars: elevated usage in playoffs
            elif base >= 15:
                adj *= 0.96    # starters: slight reduction (tighter defense)
            else:
                adj *= 0.88    # role players: significant reduction
        if is_b2b:
            adj *= _NBA_B2B_FACTOR
        return round(adj * game_total_scale, 1)

    if prop_type == "Rebounds Over":
        base = pstats.get("reb", 0.0)
        min_base = 5.0 if playoff else 2.0
        if base < min_base:
            return None
        # Combined scoring as pace proxy: higher-scoring games = more possessions = more boards
        avg_off = (team_stats.get("off_rtg", _NBA_LEAGUE_AVG) + opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)) / 2
        pace_proxy = avg_off / _NBA_LEAGUE_AVG
        if playoff:
            if base >= 10:
                adj = base * 1.03 * pace_proxy
            elif base >= 7:
                adj = base * 0.97 * pace_proxy
            else:
                adj = base * 0.90 * pace_proxy
        else:
            adj = base * pace_proxy
        return round(adj * (0.95 if is_b2b else 1.0) * game_total_scale, 1)

    if prop_type == "Assists Over":
        base = pstats.get("ast", 0.0)
        min_base = 4.0 if playoff else 1.0
        if base < min_base:
            return None
        # Opponent off_rtg as pace proxy: faster offenses generate more assist opportunities
        opp_off = opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)
        pace_proxy = opp_off / _NBA_LEAGUE_AVG
        adj = base * pace_proxy
        if playoff:
            if base >= 7:
                adj *= 1.03   # elite playmakers: usage stays high
            elif base >= 5:
                adj *= 0.96   # solid playmakers: slightly tighter playoff defense
            else:
                adj *= 0.90   # marginal passers: fewer opportunities
        return round(adj * (0.95 if is_b2b else 1.0) * game_total_scale, 1)

    if prop_type == "Steals Over":
        base = pstats.get("stl", 0.0)
        min_base = 0.5 if playoff else 0.3
        if base < min_base:
            return None
        # Faster offenses create more steal opportunities
        opp_off = opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)
        adj = base * (opp_off / _NBA_LEAGUE_AVG)
        return round(adj * (0.94 if is_b2b else 1.0) * game_total_scale, 2)

    if prop_type == "Blocks Over":
        base = pstats.get("blk", 0.0)
        min_base = 0.5 if playoff else 0.3
        if base < min_base:
            return None
        # Shot-heavy offenses create more block opportunities
        opp_off = opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)
        adj = base * (opp_off / _NBA_LEAGUE_AVG)
        return round(adj * (0.94 if is_b2b else 1.0) * game_total_scale, 2)

    if prop_type == "Threes Over":
        base = pstats.get("three_pm", 0.0)
        min_base = 1.5 if playoff else 0.5
        if base < min_base:
            return None
        # Opponent def_rtg proxy: worse defenses allow more 3PM opportunities
        opp_def = opp_stats.get("def_rtg", _NBA_LEAGUE_AVG)
        opp_def_adj = opp_def / _NBA_LEAGUE_AVG
        if playoff:
            if base >= 3.0:
                adj = base * 1.02 * opp_def_adj
            elif base >= 2.0:
                adj = base * 0.96 * opp_def_adj
            else:
                adj = base * 0.90 * opp_def_adj
        else:
            adj = base * opp_def_adj
        return round(adj * (0.95 if is_b2b else 1.0) * game_total_scale, 1)

    return None


# ---------------------------------------------------------------------------
# MLB batter stat projections
# ---------------------------------------------------------------------------

_LEAGUE_AVG_FIP  = 4.20
_LEAGUE_AVG_WHIP = 1.30
_LEAGUE_K_PCT    = 0.228


def _pitcher_fip_adj(pitcher_fip: float, pitcher_xfip: Optional[float]) -> float:
    """
    Multiplier for batter stat projections based on pitcher FIP/xFIP.
    Higher (worse) FIP → multiplier > 1.0 (batters score more).
    Lower (better) FIP → multiplier < 1.0 (batters score less).
    Blends xFIP when available (more stable, removes HR luck).
    """
    fip = pitcher_xfip if pitcher_xfip is not None else pitcher_fip
    raw = 0.5 + 0.5 * max(fip, 2.0) / _LEAGUE_AVG_FIP
    return min(max(raw, 0.70), 1.35)


def _pitcher_whip_adj(pitcher_whip: float) -> float:
    """
    Multiplier for hit props based on pitcher WHIP.
    WHIP directly measures hits+walks per inning — most relevant signal for hit props.
    """
    raw = pitcher_whip / _LEAGUE_AVG_WHIP
    return min(max(raw, 0.70), 1.35)


def _k_matchup_factor(batter_k_pct: float, pitcher_k9: float) -> float:
    """
    Penalty when a high-K batter faces a high-strikeout pitcher.
    Reduces hit/TB/HRR projections proportionally.
    """
    k9_ratio = min(pitcher_k9 / 9.0, 1.5)
    penalty  = max(0.0, batter_k_pct - _LEAGUE_K_PCT) * k9_ratio * 0.5
    return max(0.85, 1.0 - penalty)


def _project_mlb_batter_stat(
    prop_type:        str,
    bstats:           Dict,
    pitcher_fip:      float,
    park_factor:      float,
    pitcher_xfip:     Optional[float] = None,
    pitcher_whip:     float = _LEAGUE_AVG_WHIP,
    pitcher_k9:       float = 8.0,
    game_total_scale: float = 1.0,
) -> Optional[float]:
    batter_k_pct = bstats.get("k_pct", _LEAGUE_K_PCT)
    fip_adj      = _pitcher_fip_adj(pitcher_fip, pitcher_xfip)
    k_adj        = _k_matchup_factor(batter_k_pct, pitcher_k9)

    if prop_type == "Hits Over":
        base = bstats.get("hits_pg", 0.0)
        if base < 0.3:
            return None
        # WHIP is more directly relevant to hits than FIP
        whip_adj = _pitcher_whip_adj(pitcher_whip)
        return round(base * whip_adj * k_adj * park_factor * game_total_scale, 2)

    if prop_type == "Total Bases Over":
        base = bstats.get("tb_pg", 0.0)
        return round(base * fip_adj * k_adj * park_factor * game_total_scale, 2) if base >= 0.5 else None

    if prop_type == "Home Runs Over":
        base = bstats.get("hr_pg", 0.0)
        return round(base * fip_adj * park_factor * game_total_scale, 3) if base >= 0.02 else None

    if prop_type == "HRR Over":
        base = bstats.get("hrr_pg", 0.0)
        return round(base * fip_adj * k_adj * park_factor * game_total_scale, 2) if base >= 0.5 else None

    return None


# ---------------------------------------------------------------------------
# NBA Props
# ---------------------------------------------------------------------------

def nba_player_props(games: List[Dict], nba_ctx: Dict, min_edge: float = None) -> List[PropPick]:
    from src.data.nba_stats import normalize as nba_normalize, get_nba_player_props_stats
    _min = min_edge if min_edge is not None else MIN_PROP_EDGE

    season_stats = nba_ctx.get("season_stats", {})
    rest_days    = nba_ctx.get("rest_days", {})
    playoff      = _is_nba_playoff()

    all_player_names = list(dict.fromkeys(
        name for game in games for name in game.get("player_props", {}).keys()
    ))
    if not all_player_names:
        logger.info("No Odds API player prop lines — skipping NBA props")
        return []

    team_names_today = [nba_normalize(t) for g in games
                        for t in [g["home_team"], g["away_team"]]]
    player_data = get_nba_player_props_stats(all_player_names, team_names_today, nba_ctx=nba_ctx)

    picks: List[PropPick] = []

    for game in games:
        home = nba_normalize(game["home_team"])
        away = nba_normalize(game["away_team"])
        game_commence = game.get("commence_time", "")
        player_props  = game.get("player_props", {})

        for player_name, prop_markets in player_props.items():
            entry = player_data.get(player_name)
            if not entry:
                continue

            pstats    = entry["stats"]
            espn_team = entry.get("team", "")
            team = home if espn_team == home else (away if espn_team == away else home)
            opp  = away if team == home else home

            team_stats = season_stats.get(team, {})
            opp_stats  = season_stats.get(opp, {})
            is_b2b     = rest_days.get(team, 1) == 0

            # Game-level environment signal from singles model
            _model_total  = game.get("model_total")
            _market_total = game.get("market_total")
            if _model_total and _market_total and _market_total > 0:
                game_total_scale = min(1.08, max(0.92, _model_total / _market_total))
            else:
                game_total_scale = 1.0

            base_research = [
                f"{team}: Net RTG {team_stats.get('net_rtg', 0):+.1f} | PPG {team_stats.get('off_rtg', 0):.1f} | OPPG {team_stats.get('def_rtg', 0):.1f}",
                f"{opp}: Net RTG {opp_stats.get('net_rtg', 0):+.1f} | PPG {opp_stats.get('off_rtg', 0):.1f} | OPPG {opp_stats.get('def_rtg', 0):.1f}",
                f"{player_name}: {pstats.get('pts',0):.1f} PPG / {pstats.get('reb',0):.1f} RPG / {pstats.get('ast',0):.1f} APG / "
                f"{pstats.get('stl',0):.2f} SPG / {pstats.get('blk',0):.2f} BPG / {pstats.get('three_pm',0):.1f} 3PM "
                f"({pstats.get('games',0)} games)",
            ]

            for prop_label, market_info in prop_markets.items():
                market_line  = market_info["line"]
                market_prob  = market_info["market_prob"]
                odds_display = market_info["odds_display"]
                over_price   = market_info["over_price"]
                book         = market_info["book"]

                # Robinhood's Points props start at Over 9.5 (10+); skip lower lines
                if prop_label == "Points Over" and market_line < 9.5:
                    continue

                model_line = _project_nba_stat(
                    prop_label, pstats, team_stats, opp_stats, is_b2b, playoff,
                    game_total_scale=game_total_scale,
                )
                if model_line is None:
                    continue
                # ⚠️ Shrink toward the market by sample size, and SKIP
                # outright when the sample is too thin. Without this, one-game
                # averages off ESPN's top-25 leaderboard produced 50 picks at a
                # median +14.0% edge. See the shrinkage block at the top of
                # this file.
                # ⚠️ SAMPLE SIZE COMES FROM THE TEAM, not the player. ESPN's
                # player endpoints return NO games-played count at all for prop
                # players — verified Oct 27 2026: every one of 43 players came
                # back 0. The two defaults that hid this were both fabrications
                # (the leaders tier defaulted to 1, _BLANK_STATS to 40), so the
                # model had never known how many games its averages covered.
                # A player cannot have played more than their team, so the
                # team's games_played (added for the NBA warm start, and real)
                # is a sound upper bound on the sample.
                _team_gp = int(team_stats.get("games_played", 0) or 0)
                _n = pstats.get("games") or 0
                _n = min(int(_n), _team_gp) if _n else _team_gp
                model_line = shrink_projection(
                    prop_label, model_line, market_line, market_prob, _n)
                if model_line is None:
                    continue

                model_prob = _cover_prob(prop_label, model_line, market_line)
                _prop_raw = model_prob
                model_prob, _prop_cap_fired = _apply_credibility_cap_dispatched(
                    model_prob, market_prob, _cred_cap("nba", NBA_CRED_CAP, "credibility_prop"), "nba", "credibility_prop"
                )
                edge       = model_prob - market_prob
                if edge < _min:
                    continue

                conf = _confidence(edge, model_line, market_line)

                signals = [
                    f"Market: Over {market_line} at {odds_display} ({book})",
                    f"Model projects {model_line} → edge {edge*100:+.1f}%",
                ]
                if prop_label == "Points Over":
                    signals.append(
                        f"{opp} allows {opp_stats.get('def_rtg',0):.1f} PPG "
                        f"({'above' if opp_stats.get('def_rtg',115)>115 else 'below'} avg)"
                    )
                if prop_label == "Rebounds Over":
                    avg_off = (team_stats.get("off_rtg", _NBA_LEAGUE_AVG) + opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)) / 2
                    signals.append(
                        f"Avg game pace: {avg_off:.1f} combined PPG "
                        f"({'above' if avg_off > _NBA_LEAGUE_AVG else 'below'} avg → "
                        f"{'more' if avg_off > _NBA_LEAGUE_AVG else 'fewer'} board opportunities)"
                    )
                if prop_label == "Assists Over":
                    opp_off = opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)
                    signals.append(
                        f"{opp} scores {opp_off:.1f} PPG "
                        f"({'above' if opp_off > _NBA_LEAGUE_AVG else 'below'} avg → "
                        f"{'more' if opp_off > _NBA_LEAGUE_AVG else 'fewer'} assist opportunities)"
                    )
                if prop_label == "Threes Over":
                    opp_def = opp_stats.get("def_rtg", _NBA_LEAGUE_AVG)
                    signals.append(
                        f"{opp} allows {opp_def:.1f} PPG "
                        f"({'above' if opp_def > _NBA_LEAGUE_AVG else 'below'} avg → "
                        f"{'more' if opp_def > _NBA_LEAGUE_AVG else 'fewer'} 3PM opportunities)"
                    )
                if prop_label in ("Steals Over", "Blocks Over"):
                    opp_off = opp_stats.get("off_rtg", _NBA_LEAGUE_AVG)
                    stat_name = "steal" if prop_label == "Steals Over" else "block"
                    signals.append(
                        f"{opp} scores {opp_off:.1f} PPG "
                        f"({'above' if opp_off > _NBA_LEAGUE_AVG else 'below'} avg → "
                        f"{'more' if opp_off > _NBA_LEAGUE_AVG else 'fewer'} {stat_name} opportunities)"
                    )
                if _model_total and _market_total and abs(game_total_scale - 1.0) >= 0.02:
                    direction = "high" if game_total_scale > 1.0 else "low"
                    signals.append(
                        f"Game total: model {_model_total} vs market {_market_total} "
                        f"({direction}-scoring environment, scale {game_total_scale:.2f}x)"
                    )
                if is_b2b:
                    signals.append(f"⚠ {team} on back-to-back — reduction applied")
                if playoff and prop_label == "Points Over":
                    pts = pstats.get("pts", 0)
                    if pts >= 23:
                        signals.append("🏆 Playoffs: star usage boost applied (+5%)")
                    elif pts >= 15:
                        signals.append("🏆 Playoffs: starter adjustment applied (-4%)")
                    else:
                        signals.append("🏆 Playoffs: role player reduction applied (-12%)")

                picks.append(PropPick(
                    sport="NBA", player=player_name, team=team, opponent=opp,
                    prop_type=prop_label,
                    model_line=model_line, market_line=market_line,
                    market_prob=round(market_prob, 4), model_prob=round(model_prob, 4),
                    edge=round(edge, 4), odds_display=odds_display, book=book,
                    confidence=conf,
                    model_margin=round(model_line - market_line, 2),
                    note=f"{book.title()}: Over {market_line} at {odds_display}. Model projects {model_line}.",
                    signals=signals,
                    research=base_research[:],
                    commence_time=game_commence,
                    model_prob_raw=round(_prop_raw, 4),
                    credibility_cap_fired=_prop_cap_fired,
                ))

    seen: set = set()
    deduped: List[PropPick] = []
    for p in picks:
        key = (p.player, p.prop_type)
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    deduped.sort(key=lambda p: (0 if p.confidence == "HIGH" else 1, -p.edge))
    # When called for display (min_edge explicitly set), don't cap here —
    # the generator applies its own MAX_PROPS_PER_SPORT cap.
    return deduped if min_edge is not None else deduped[:6]


# ---------------------------------------------------------------------------
# MLB Props
# ---------------------------------------------------------------------------

def mlb_player_props(games: List[Dict], pitcher_stats_map: Dict, min_edge: float = None) -> List[PropPick]:
    from src.data.mlb_stats import get_park_factor, get_batter_props_stats, get_team_batting_stats
    _min = min_edge if min_edge is not None else MIN_PROP_EDGE
    playoff = _is_mlb_playoff()
    picks: List[PropPick] = []

    for game in games:
        home  = game.get("home_team", "")
        away  = game.get("away_team", "")
        venue = game.get("venue", "")
        game_commence = game.get("commence_time", "")
        player_props  = game.get("player_props", {})
        if not player_props:
            continue

        pf           = get_park_factor(venue)
        home_team_id = game.get("home_team_id")
        away_team_id = game.get("away_team_id")
        home_pitcher = game.get("home_pitcher_name", "TBD")
        away_pitcher = game.get("away_pitcher_name", "TBD")
        home_p_stats = pitcher_stats_map.get(home_pitcher, {})
        away_p_stats = pitcher_stats_map.get(away_pitcher, {})
        ump_k_factor = game.get("umpire_k_factor", 1.0)
        ump_name     = game.get("umpire_name", "")

        # Pre-fetch batter stats for both teams
        batter_names = [
            name for name, markets in player_props.items()
            if any(pt in markets for pt in ["Hits Over","Total Bases Over","Home Runs Over","HRR Over"])
        ]
        batter_stats: Dict[str, Dict] = {}
        # Track which team each batter is on
        batter_team:  Dict[str, str]  = {}
        if batter_names:
            if home_team_id:
                home_batters = get_batter_props_stats(home_team_id, batter_names)
                for bn in home_batters:
                    batter_stats[bn] = home_batters[bn]
                    batter_team[bn]  = home
            if away_team_id:
                away_batters = get_batter_props_stats(away_team_id, batter_names)
                for bn in away_batters:
                    if bn not in batter_stats:   # home takes precedence if duplicate
                        batter_stats[bn] = away_batters[bn]
                        batter_team[bn]  = away

        for player_name, prop_markets in player_props.items():
            for prop_label, market_info in prop_markets.items():
                market_line  = market_info["line"]
                market_prob  = market_info["market_prob"]
                odds_display = market_info["odds_display"]
                over_price   = market_info["over_price"]
                book         = market_info["book"]

                # ── Pitcher strikeouts ──────────────────────────────────────
                if prop_label == "Strikeouts Over":
                    stats = pitcher_stats_map.get(player_name, {})
                    if not stats or stats.get("innings_pitched", 0) < 20:
                        continue

                    k9    = stats.get("k_per_9", 7.0)
                    fip   = stats.get("fip", 4.20)
                    xfip  = stats.get("xfip")
                    babip = stats.get("babip")
                    ip    = stats.get("innings_pitched", 0)
                    era   = stats.get("era", 4.50)
                    bb9   = stats.get("bb_per_9", 3.0)
                    hr9   = stats.get("hr_per_9", 1.2)
                    avg_ip_start = stats.get("avg_ip_per_start")
                    base_innings = min(7.0, max(4.0, avg_ip_start)) if avg_ip_start else 5.5
                    expected_innings = min(MLB_PLAYOFF_STARTER_IP, base_innings) if playoff else base_innings

                    if player_name == home_pitcher:
                        team, opp, opp_team_id = home, away, away_team_id
                    else:
                        team, opp, opp_team_id = away, home, home_team_id

                    LEAGUE_K_PCT = 0.228
                    opp_k_pct   = LEAGUE_K_PCT
                    if opp_team_id:
                        try:
                            opp_bat   = get_team_batting_stats(opp_team_id)
                            opp_k_pct = opp_bat.get("k_pct", LEAGUE_K_PCT)
                        except Exception:
                            pass

                    era_trap = (babip is not None and isinstance(babip, float)
                                and babip < 0.260 and ip < 60 and era < fip - 0.40)

                    k9_adj     = round(k9 * ump_k_factor * (opp_k_pct / LEAGUE_K_PCT), 1)
                    model_line = round(k9_adj / 9 * expected_innings, 1)
                    # Starters have no `games` field here, so innings stand in:
                    # ~5.5 IP per start. 20 IP is four starts of evidence, not
                    # a season.
                    model_line = shrink_projection(
                        prop_label, model_line, market_line, market_prob,
                        int((ip or 0) / 5.5))
                    if model_line is None:
                        continue

                    model_prob = _cover_prob(prop_label, model_line, market_line)
                    _prop_raw = model_prob
                    model_prob, _prop_cap_fired = _apply_credibility_cap_dispatched(
                        model_prob, market_prob, _cred_cap("mlb", MLB_CRED_CAP, "credibility_prop"), "mlb", "credibility_prop"
                    )
                    edge       = model_prob - market_prob
                    if edge < _min:
                        continue

                    conf     = _confidence(edge, model_line, market_line)
                    xfip_str = f" / xFIP {xfip:.2f}" if xfip else ""
                    babip_str= f" | BABIP {babip:.3f}" if babip else ""

                    signals = [
                        f"Market: Over {market_line} Ks at {odds_display} ({book})",
                        f"K/9 {k9:.1f} (adj {k9_adj:.1f}) → {model_line} Ks in {expected_innings} inn | Edge {edge*100:+.1f}%",
                        f"FIP {fip:.2f}{xfip_str}{babip_str}",
                        f"Opp K%: {opp_k_pct:.1%} vs league avg {LEAGUE_K_PCT:.1%}",
                    ]
                    if ump_name and abs(ump_k_factor - 1.0) >= 0.03:
                        signals.append(f"👨‍⚖️ Umpire {ump_name}: K factor {ump_k_factor:.2f}x")
                    if era_trap:
                        signals.append(f"⚠ ERA trap: BABIP {babip:.3f} — ERA likely luck-driven")

                    picks.append(PropPick(
                        sport="MLB", player=player_name, team=team, opponent=opp,
                        prop_type=prop_label,
                        model_line=model_line, market_line=market_line,
                        market_prob=round(market_prob, 4), model_prob=round(model_prob, 4),
                        edge=round(edge, 4), odds_display=odds_display, book=book,
                        confidence=conf, model_margin=round(k9_adj - 7.0, 1),
                        note=f"{book.title()}: Over {market_line} Ks at {odds_display}. Model: {model_line} Ks in {expected_innings} inn.",
                        signals=signals,
                        research=[
                            f"{player_name}: ERA {era:.2f} | FIP {fip:.2f}{xfip_str} | K/9 {k9:.1f} | BB/9 {bb9:.1f} | HR/9 {hr9:.2f}{babip_str}",
                            f"Season IP: {ip:.0f} | Projected start: ~{expected_innings} inn "
                            f"({'actual avg: ' + str(avg_ip_start) + ' inn/start' if avg_ip_start else 'using default 5.5'})",
                            f"Venue: {venue} (park factor {pf:.2f})" if venue else "",
                        ],
                        commence_time=game_commence,
                        model_prob_raw=round(_prop_raw, 4),
                        credibility_cap_fired=_prop_cap_fired,
                    ))
                    continue

                # ── Batter props ────────────────────────────────────────────
                bstats = batter_stats.get(player_name)
                if not bstats:
                    continue

                team = batter_team.get(player_name, home)
                opp  = away if team == home else home
                facing_p_stats = away_p_stats if team == home else home_p_stats
                facing_name    = away_pitcher if team == home else home_pitcher
                pitcher_fip    = facing_p_stats.get("fip", 4.20)
                pitcher_xfip   = facing_p_stats.get("xfip")
                pitcher_whip   = facing_p_stats.get("whip", 1.30)
                pitcher_k9     = facing_p_stats.get("k_per_9", 8.0)

                # Game-level run environment from singles model
                _model_total  = game.get("model_total")
                _market_total = game.get("market_total")
                if _model_total and _market_total and _market_total > 0:
                    mlb_game_scale = min(1.10, max(0.90, _model_total / _market_total))
                else:
                    mlb_game_scale = 1.0

                model_line = _project_mlb_batter_stat(
                    prop_label, bstats, pitcher_fip, pf,
                    pitcher_xfip=pitcher_xfip,
                    pitcher_whip=pitcher_whip,
                    pitcher_k9=pitcher_k9,
                    game_total_scale=mlb_game_scale,
                )
                if model_line is None:
                    continue
                # ⚠️ Shrink toward the market by sample size, and SKIP
                # outright when the sample is too thin. Without this, one-game
                # averages off ESPN's top-25 leaderboard produced 50 picks at a
                # median +14.0% edge. See the shrinkage block at the top of
                # this file.
                model_line = shrink_projection(
                    prop_label, model_line, market_line, market_prob,
                    bstats.get("games", 0))
                if model_line is None:
                    continue

                model_prob = _cover_prob(prop_label, model_line, market_line)
                _prop_raw = model_prob
                model_prob, _prop_cap_fired = _apply_credibility_cap_dispatched(
                    model_prob, market_prob, _cred_cap("mlb", MLB_CRED_CAP, "credibility_prop"), "mlb", "credibility_prop"
                )
                edge       = model_prob - market_prob
                if edge < _min:
                    continue

                conf = _confidence(edge, model_line, market_line)

                xfip_str   = f" / xFIP {pitcher_xfip:.2f}" if pitcher_xfip else ""
                bk_pct_str = f" | K% {bstats.get('k_pct', 0):.1%}"
                _k_factor  = _k_matchup_factor(bstats.get("k_pct", _LEAGUE_K_PCT), pitcher_k9)

                picks.append(PropPick(
                    sport="MLB", player=player_name, team=team, opponent=opp,
                    prop_type=prop_label,
                    model_line=round(model_line, 2), market_line=market_line,
                    market_prob=round(market_prob, 4), model_prob=round(model_prob, 4),
                    edge=round(edge, 4), odds_display=odds_display, book=book,
                    confidence=conf, model_margin=round(model_line - market_line, 2),
                    note=f"{book.title()}: Over {market_line} at {odds_display}. Model: {model_line:.2f}.",
                    signals=[
                        f"Market: Over {market_line} at {odds_display} ({book})",
                        f"Model projects {model_line:.2f} → edge {edge*100:+.1f}%",
                        f"vs {facing_name} (FIP {pitcher_fip:.2f}{xfip_str} | WHIP {pitcher_whip:.2f}) | Park {pf:.2f}",
                        *(
                            [f"Game total: model {_model_total} vs market {_market_total} "
                             f"({'high' if mlb_game_scale > 1.0 else 'low'}-scoring environment, "
                             f"scale {mlb_game_scale:.2f}x)"]
                            if _model_total and _market_total and abs(mlb_game_scale - 1.0) >= 0.02
                            else []
                        ),
                        *(
                            [f"K% matchup: batter {bstats.get('k_pct', _LEAGUE_K_PCT):.1%} vs "
                             f"pitcher {pitcher_k9:.1f} K/9 → -{(1 - _k_factor):.1%} suppression"]
                            if prop_label in ("Hits Over", "Total Bases Over", "HRR Over")
                            and _k_factor <= 0.95
                            else []
                        ),
                    ],
                    research=[
                        f"{player_name}: AVG {bstats['avg']:.3f} | OBP {bstats['obp']:.3f} | "
                        f"H/G {bstats['hits_pg']:.2f} | TB/G {bstats['tb_pg']:.2f} | "
                        f"HR/G {bstats['hr_pg']:.3f} | HRR/G {bstats['hrr_pg']:.2f}{bk_pct_str} ({bstats['pa']} PA)",
                        f"Facing {facing_name}: FIP {pitcher_fip:.2f}{xfip_str} | WHIP {pitcher_whip:.2f} | K/9 {pitcher_k9:.1f}",
                        f"Park factor {pf:.2f} at {venue}" if venue else "",
                    ],
                    commence_time=game_commence,
                    model_prob_raw=round(_prop_raw, 4),
                    credibility_cap_fired=_prop_cap_fired,
                ))

    seen: set = set()
    deduped: List[PropPick] = []
    for p in picks:
        key = (p.player, p.prop_type)
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    deduped.sort(key=lambda p: (0 if p.confidence == "HIGH" else 1, -p.edge))
    return deduped if min_edge is not None else deduped[:6]
