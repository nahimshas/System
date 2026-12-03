"""What happened to a prop's player — a short factual note for the debrief.

User request (Dec 3 2026): the budget cards in the nightly debrief carry a line
about the game; props should get the same, about the PLAYER: did he play, how
much, was it a blowout, foul trouble, cold or hot shooting, how much volume he
got, and how close the result was to the line.

DETERMINISTIC on purpose, like the rest of the debrief (the Claude routines are
paused): every sentence is built from ESPN's box score plus the matchup
features logged that morning (his usual minutes). Nothing is guessed — when
minutes collapse in a close game with no listed reason, the note says so and
says to check the news, rather than inventing an injury.

Pure function `story(...)`; `stories_for(props, date)` does the fetching and
never raises (a missing note must never block the debrief).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: Final margin at or beyond which starters usually sit late.
BLOWOUT_MARGIN = {"NBA": 20, "NHL": 4, "NFL": 21, "MLB": 7}
#: Minutes vs his usual: at or below LOW reads as "limited", at or above HIGH
#: as "heavy".
LOW_MINUTES, HIGH_MINUTES = 0.70, 1.20
_UNIT = {"NBA": ("point", "points"), "NHL": ("goal", "goals"),
         "NFL": ("point", "points"), "MLB": ("run", "runs")}


# ── box score helpers ────────────────────────────────────────────────────────

def _num(raw: Any) -> Optional[float]:
    try:
        return float(str(raw))
    except (TypeError, ValueError):
        return None


def _made_att(raw: Any) -> Tuple[Optional[int], Optional[int]]:
    s = str(raw or "")
    for sep in ("-", "/"):
        if sep in s and not s.startswith("-"):
            a, b = s.split(sep, 1)
            try:
                return int(a), int(b)
            except ValueError:
                return None, None
    return None, None


def _toi_minutes(raw: Any) -> Optional[float]:
    s = str(raw or "")
    if ":" in s:
        m, sec = s.split(":", 1)
        try:
            return int(m) + int(sec) / 60.0
        except ValueError:
            return None
    return _num(s)


def _player_box(summary: Dict, player: str) -> Dict[str, Any]:
    """Everything ESPN lists for this player: merged stat keys, flags, team id.
    {} when he is not in the box at all."""
    from src.data.player_names import resolve
    names, entries = [], []
    for team in (summary.get("boxscore") or {}).get("players") or []:
        tid = str((team.get("team") or {}).get("id") or "")
        for grp in team.get("statistics") or []:
            keys = grp.get("keys") or []
            for a in grp.get("athletes") or []:
                nm = (a.get("athlete") or {}).get("displayName") or ""
                if nm:
                    names.append(nm)
                    entries.append((nm, tid, keys, a))
    hit, _tier = resolve(player, list(dict.fromkeys(names)))
    if hit is None:
        return {}
    out: Dict[str, Any] = {"stats": {}}
    for nm, tid, keys, a in entries:
        if nm != hit:
            continue
        out["team_id"] = tid
        for flag in ("didNotPlay", "ejected", "starter", "reason"):
            if a.get(flag) is not None:
                out[flag] = a.get(flag)
        for k, v in zip(keys, a.get("stats") or []):
            out["stats"].setdefault(k, v)
    return out


def _injury(summary: Dict, player: str) -> Optional[Tuple[str, str]]:
    """(status, type) from the game's injury list, e.g. ('Out', 'Knee')."""
    from src.data.player_names import same_player
    for team in summary.get("injuries") or []:
        for i in team.get("injuries") or []:
            nm = (i.get("athlete") or {}).get("displayName") or ""
            if nm and same_player(nm, player):
                return (str(i.get("status") or ""),
                        str((i.get("details") or {}).get("type") or ""))
    return None


def _score(summary: Dict, team_id: Optional[str]) -> Tuple[Optional[float], Optional[float], int]:
    """(his team's score, opponent's score, periods played)."""
    try:
        comp = (summary.get("header") or {}).get("competitions", [{}])[0]
        mine = opp = None
        for c in comp.get("competitors") or []:
            s = _num(c.get("score"))
            if team_id and str(c.get("id") or (c.get("team") or {}).get("id")) == str(team_id):
                mine = s
            else:
                opp = s
        period = int(((comp.get("status") or {}).get("period")) or 0)
        return mine, opp, period
    except Exception:
        return None, None, 0


# ── the note ─────────────────────────────────────────────────────────────────

def story(sport: str, prop: Dict[str, Any], result: str, actual: Optional[float],
          features: Optional[Dict[str, Any]], summary: Dict) -> str:
    """Two or three short sentences on what happened to this player.

    `prop` needs player, prop_type, side, market_line. `result` is
    WON/LOST/DNP/PENDING. Returns "" when there is nothing reliable to say.
    """
    sport = (sport or "").upper()
    player = prop.get("player") or ""
    if not summary or not player:
        return ""
    f = features or {}
    box = _player_box(summary, player)
    inj = _injury(summary, player)
    stats = box.get("stats") or {}
    out: List[str] = []

    # ── did not play ──
    if result == "DNP" or box.get("didNotPlay") or (not box and result != "PENDING"):
        why = ""
        if inj and inj[1]:
            why = f" — listed {inj[0].lower() or 'injured'} ({inj[1].lower()})"
        elif str(box.get("reason") or "").strip():
            why = f" — {str(box['reason']).strip().lower()}"
        return f"Did not play{why}. The bet is void, not a loss."

    if box.get("ejected"):
        out.append("He was ejected.")

    mine, opp, period = _score(summary, box.get("team_id"))
    margin = (mine - opp) if (mine is not None and opp is not None) else None
    blowout = margin is not None and abs(margin) >= BLOWOUT_MARGIN.get(sport, 99)
    one, many = _UNIT.get(sport, ("point", "points"))
    overtime = (sport == "NBA" and period > 4) or (sport == "NHL" and period > 3) \
        or (sport == "NFL" and period > 4)

    # ── minutes (NBA minutes, NHL time on ice) ──
    mins = None
    if sport == "NBA":
        mins = _num(stats.get("minutes"))
    elif sport == "NHL":
        mins = _toi_minutes(stats.get("timeOnIce"))
    usual = f.get("minutes_season")
    minutes_said = False
    if mins is not None and usual:
        r = mins / float(usual)
        m_txt = f"{mins:.0f} min" if sport == "NBA" else f"{mins:.0f} min of ice time"
        if r <= LOW_MINUTES:
            fouls = _num(stats.get("fouls"))
            if blowout:
                out.append(f"Played only {m_txt} (usually {usual:.0f}) — the game was a "
                           f"{abs(margin):.0f}-{one} blowout, so he sat late.")
            elif sport == "NBA" and fouls is not None and fouls >= 5:
                out.append(f"Foul trouble ({fouls:.0f} fouls) held him to {m_txt} "
                           f"(usually {usual:.0f}).")
            elif inj:
                out.append(f"Played only {m_txt} (usually {usual:.0f}); he was on the "
                           f"injury report ({inj[1].lower() or inj[0].lower()}).")
            else:
                out.append(f"Played only {m_txt} (usually {usual:.0f}) in a game that "
                           f"wasn't a blowout — check the news for an injury or a "
                           f"coaching decision.")
            minutes_said = True
        elif r >= HIGH_MINUTES:
            why = " — the game went to overtime" if overtime else ""
            out.append(f"Heavy workload: {m_txt} (usually {usual:.0f}){why}.")
            minutes_said = True

    # ── how he got there (volume / efficiency) ──
    ptype = str(prop.get("prop_type") or "")
    if sport == "NBA":
        fgm, fga = _made_att(stats.get("fieldGoalsMade-fieldGoalsAttempted"))
        tpm, tpa = _made_att(stats.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
        if ptype.startswith("Threes") and tpa is not None:
            if tpa <= 2:
                out.append(f"He only took {tpa} three{'s' if tpa != 1 else ''}.")
            else:
                pct = tpm / tpa if tpa else 0
                tone = "Cold from deep" if pct < 0.25 else ("Hot from deep" if pct >= 0.5 else "From three")
                out.append(f"{tone}: {tpm}-of-{tpa}.")
        elif ptype.startswith("Points") and fga:
            pct = fgm / fga
            if fga >= 8 and pct < 0.35:
                out.append(f"Cold shooting night: {fgm}-of-{fga} from the field.")
            elif fga >= 6 and pct >= 0.60:
                out.append(f"Efficient shooting: {fgm}-of-{fga} from the field.")
            elif fga <= 6 and not minutes_said:
                out.append(f"Low volume: only {fga} shots.")
    elif sport == "NHL":
        shots = _num(stats.get("shotsTotal"))
        pp = _toi_minutes(stats.get("powerPlayTimeOnIce"))
        g, a = _num(stats.get("goals")), _num(stats.get("assists"))
        if shots is not None and ptype.split()[0] in ("Goals", "Points", "Assists"):
            parts = []
            if ptype.startswith("Points") and g is not None and a is not None and (g or a):
                parts.append(f"{g:.0f} goal{'s' if g != 1 else ''}, {a:.0f} assist{'s' if a != 1 else ''}")
            parts.append(f"{shots:.0f} shot{'s' if shots != 1 else ''} on goal")
            if pp and pp >= 2:
                parts.append(f"{pp:.0f} min on the power play")
            txt = ", ".join(parts)
            out.append(txt[0].upper() + txt[1:] + ".")
    elif sport == "NFL":
        if ptype.startswith(("Receptions", "Receiving")):
            rec, tgt, yds = (_num(stats.get("receptions")), _num(stats.get("receivingTargets")),
                             _num(stats.get("receivingYards")))
            if rec is not None:
                t = f" on {tgt:.0f} target{'s' if tgt != 1 else ''}" if tgt is not None else ""
                out.append(f"{rec:.0f} catch{'es' if rec != 1 else ''}{t} for {yds or 0:.0f} yards.")
        elif ptype.startswith(("Rushing", "Rush +")):
            att, yds = _num(stats.get("rushingAttempts")), _num(stats.get("rushingYards"))
            if att is not None:
                out.append(f"{att:.0f} carr{'ies' if att != 1 else 'y'} for {yds or 0:.0f} yards.")
        elif ptype.startswith("Passing"):
            c, a = _made_att(stats.get("completions/passingAttempts"))
            yds, td = _num(stats.get("passingYards")), _num(stats.get("passingTouchdowns"))
            if a:
                out.append(f"{c}-of-{a} passing for {yds or 0:.0f} yards, {td or 0:.0f} TD.")

    # ── game script (when minutes did not already say it) ──
    if margin is not None and not minutes_said:
        if blowout:
            out.append(f"His team {'won' if margin > 0 else 'lost'} by {abs(margin):.0f} — a blowout.")
        elif overtime:
            out.append("The game went to overtime.")

    # ── how close to the line ──
    try:
        rung = float(prop.get("market_line"))
        side = str(prop.get("side") or "Yes")
        if actual is not None and result in ("WON", "LOST"):
            if side == "No":
                room = (rung - 1) - actual        # "under N": wins at <= N-1
            else:
                room = actual - rung
            need = (f"{rung - 1:g} or fewer" if side == "No" else f"{rung:g}+")
            if result == "LOST" and room == -1:
                out.append("Went one over." if side == "No" else "Missed by one.")
            elif result == "LOST":
                out.append(f"Finished with {actual:g}; the bet needed {need}.")
            elif result == "WON" and room == 0 and not (side == "No" and rung <= 1):
                out.append("One more would have lost it." if side == "No"
                           else "Landed exactly on the line.")
            elif result == "WON" and side != "No" and rung >= 3 and actual >= 1.5 * rung:
                out.append(f"Cleared it easily ({actual:g} vs {rung:g}+).")
    except (TypeError, ValueError):
        pass

    return " ".join(out[:3])


def stories_for(props: List[Dict[str, Any]], date_str: str) -> Dict[int, str]:
    """{index in `props`: note}. Fetches each game's box score once. Never raises.

    `props` items are the debrief's prop rows plus `_features` (the matchup
    dict from the prop log) and `_market_line` / `_side` / `_prop_type`.
    """
    out: Dict[int, str] = {}
    try:
        from datetime import date as _d
        from src.data.prop_outcomes import (_espn_paths_by_sport, _get_scoreboard,
                                            _get_summary, _find_event_id)
        paths = _espn_paths_by_sport()
        day = _d.fromisoformat(date_str)
        boards: Dict[str, List[Dict]] = {}
        summaries: Dict[str, Dict] = {}
        for i, p in enumerate(props):
            try:
                if p.get("result") == "PENDING":
                    continue
                sport = str(p.get("sport") or "").upper()
                path = paths.get(sport)
                if not path:
                    continue
                if sport not in boards:
                    boards[sport] = _get_scoreboard(path, day)
                eid = _find_event_id(boards[sport], p.get("team", ""), p.get("opponent", ""))
                if not eid:
                    continue
                if eid not in summaries:
                    summaries[eid] = _get_summary(path, eid)
                txt = story(sport, {"player": p.get("player"),
                                    "prop_type": p.get("_prop_type"),
                                    "side": p.get("_side"),
                                    "market_line": p.get("_market_line")},
                            p.get("result"), p.get("actual"), p.get("_features"),
                            summaries[eid])
                if txt:
                    out[i] = txt
            except Exception as e:
                logger.debug(f"prop story failed for {p.get('player')}: {e}")
    except Exception as e:
        logger.warning(f"prop stories unavailable (non-fatal): {e}")
    return out
