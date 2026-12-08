"""One short label for games that are NOT ordinary regular-season games
(user, Dec 7 2026): "NBA Cup - Semifinals · knockout", "Playoffs", ...
DISPLAY ONLY. Built from what src/data/game_types.py already stamps on each
game dict (ESPN's per-event `season.type` and competition-notes headline), so
it costs no extra requests.

Why it matters: knockout and playoff games shorten benches and lengthen
stars' minutes. Dec 4 2026: Naji Marshall played 5 minutes in an NBA Cup
quarterfinal after averaging ~24 — the card gave no hint it was not a normal
game.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

_TYPE_LABEL = {"play_in": "Play-In", "postseason": "Playoffs", "superbowl": "Super Bowl"}
_KNOCKOUT = re.compile(r"quarterfinal|semifinal|final|championship|knockout|elimination", re.I)


def label(game: Optional[Dict[str, Any]]) -> str:
    """'' for an ordinary game, else a short chip label."""
    g = game or {}
    note = str(g.get("season_game_note") or "").strip()
    gtype = str(g.get("season_game_type") or "")
    base = note or _TYPE_LABEL.get(gtype, "")
    if not base:
        return ""
    knockout = gtype in ("postseason", "play_in", "superbowl") or bool(_KNOCKOUT.search(note))
    if knockout and "knockout" not in base.lower():
        base += " · knockout"
    return base
