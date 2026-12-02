"""Canonical PLAYER-name matching, shared by every place that joins a player
across feeds (Kalshi ladder -> ESPN roster, ESPN injuries, ESPN box scores).

WHY THIS EXISTS (Dec 2 2026)
Kalshi writes "Luka Dončić", ESPN's roster "Luka Doncic". The prop selector
keyed players on `.lower()`, so every accented player was silently dropped:
six on one slate, including Dončić and Jokić. The same class of mismatch also
comes from:
  * suffixes ............ "Jaren Jackson Jr." / "Jaren Jackson", "Gary Payton II"
  * punctuation ......... "P.J. Washington" / "PJ Washington", "De'Aaron" / "DeAaron"
  * hyphens ............. "Karl-Anthony Towns" / "Karl Anthony Towns"
  * short first names ... "Cam Johnson" / "Cameron Johnson", "Mitch" / "Mitchell"
  * transliteration ..... "Egor Dëmin" / "Yegor Demin", "Artemi" / "Artemiy"
A dropped player looks exactly like a player with no market, so none of these
ever raised an error. One module on purpose — the same lesson as
team_names.expand_city().

HOW MATCHING WORKS — resolve(name, pool)
`pool` is the set of people the name can legitimately refer to (the two
rosters in that game, or the players in that box score). Tiers, first hit wins:
  1. exact       canonical keys equal (accents, case, punctuation, suffix folded)
  2. initial     same surname + same first initial, and only one such person
  3. surname     same surname, and only one person in the pool has it
  4. fuzzy       closest full name by similarity, only if clearly the best
Every tier after 1 demands UNIQUENESS: "Jalen Williams" and "Jaylin Williams"
play for the same team, so an ambiguous name returns None rather than a guess.
A wrong player is worse than a missing one — it grades a bet on someone
else's box score.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Dict, Iterable, Optional, Tuple

#: Name-suffix tokens dropped from the END of a name (generational markers).
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}

#: Fuzzy tier: minimum similarity, and how far ahead of the runner-up it must be.
FUZZY_MIN = 0.85
FUZZY_MARGIN = 0.06

#: Transliteration: letter groups that different feeds spell differently for
#: the same name (mostly Cyrillic / Slavic). Applied only to the comparison
#: form used by the fuzzy tier, never to the exact key.
_TRANSLIT = (("yeg", "eg"), ("iy", "i"), ("ii", "i"), ("yi", "i"), ("ks", "x"),
             ("kh", "h"), ("tch", "ch"), ("ck", "k"), ("y", "i"), ("w", "v"))


def name_key(name: Any) -> str:
    """The ONE canonical key for a player name.

    lowercase · accents folded · apostrophes/periods removed · hyphens to
    spaces · generational suffix (Jr, Sr, II, III, IV, V) removed · single
    spaces. "Jaren Jackson Jr." -> "jaren jackson"; "P.J. Tucker" -> "pj tucker";
    "Luka Dončić" -> "luka doncic".
    """
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[.'’`]", "", s)          # P.J. -> pj, De'Aaron -> deaaron
    s = re.sub(r"[-_,/]", " ", s)          # Karl-Anthony -> karl anthony
    s = re.sub(r"[^a-z0-9 ]", "", s)
    toks = s.split()
    while len(toks) > 1 and toks[-1] in _SUFFIXES:
        toks.pop()
    return " ".join(toks)


def _parts(key: str) -> Tuple[str, str]:
    toks = key.split()
    if not toks:
        return "", ""
    return toks[0], toks[-1]


def _translit(s: str) -> str:
    for a, b in _TRANSLIT:
        s = s.replace(a, b)
    return s


def same_player(a: Any, b: Any) -> bool:
    """Pairwise check for when there is no pool to test uniqueness against
    (e.g. an injury list entry vs the player on the card). Exact key, or same
    surname + same first initial."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    (fa, la), (fb, lb) = _parts(ka), _parts(kb)
    return bool(la) and la == lb and fa[:1] == fb[:1]


def resolve(name: Any, pool: Iterable[Any]) -> Tuple[Optional[Any], str]:
    """Match `name` to ONE entry of `pool`. Returns (entry, tier) or (None, "").

    `pool` items are the candidates' names as their own feed spells them; the
    returned entry is that original string, so the caller can index its own
    dicts with it. tier is "exact", "initial", "surname" or "fuzzy".
    """
    k = name_key(name)
    if not k:
        return None, ""
    keyed: Dict[str, list] = {}
    for p in pool:
        pk = name_key(p)
        if pk:
            keyed.setdefault(pk, []).append(p)
    if not keyed:
        return None, ""

    # 1. exact
    if k in keyed:
        hits = keyed[k]
        return (hits[0], "exact") if len({name_key(h) for h in hits}) == 1 else (None, "")

    first, last = _parts(k)

    # 2. same surname + same first initial, unique
    cands = [pk for pk in keyed if _parts(pk)[1] == last and _parts(pk)[0][:1] == first[:1]]
    if len(cands) == 1:
        return keyed[cands[0]][0], "initial"
    if len(cands) > 1:
        return None, ""          # ambiguous (Jalen / Jaylin Williams): never guess

    # 3. same surname, unique in the pool, first names at least resemble
    #    each other (Egor / Yegor) — a lone "Smith" is not enough on its own.
    def _first_ok(pk: str) -> bool:
        fb = _parts(pk)[0]
        return difflib.SequenceMatcher(None, _translit(first), _translit(fb)).ratio() >= 0.5
    cands = [pk for pk in keyed if _parts(pk)[1] == last]
    if len(cands) == 1 and not _first_ok(cands[0]):
        cands = []
    if len(cands) == 1:
        return keyed[cands[0]][0], "surname"
    if len(cands) > 1:
        return None, ""

    # 4. fuzzy on transliterated full names: clearly-best only
    tk = _translit(k)
    scored = sorted(((difflib.SequenceMatcher(None, tk, _translit(pk)).ratio(), pk)
                     for pk in keyed), reverse=True)
    best = scored[0]
    runner = scored[1][0] if len(scored) > 1 else 0.0
    if best[0] >= FUZZY_MIN and best[0] - runner >= FUZZY_MARGIN:
        return keyed[best[1]][0], "fuzzy"
    return None, ""
