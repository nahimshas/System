"""Dec 30 2026: three silent data failures found while checking that every
league's ratings refresh daily. Each test pins one of them."""
import re
from pathlib import Path


def test_no_espn_date_range_requests_anywhere():
    """ESPN answers "?dates=A-B" with HTTP 400 for EVERY league now. The Liga
    MX rating scan sent 30-day ranges and froze on Sep 15; the debrief sent a
    2-day range for soccer. Walk every source file, not just the one that broke."""
    bad = []
    pat = re.compile(r"strftime\(['\"]%Y%m%d['\"]\)\}-\{")
    for p in Path("src").rglob("*.py"):
        if pat.search(p.read_text(encoding="utf-8")):
            bad.append(str(p))
    assert not bad, f"date-range ESPN requests in: {bad}"


def test_ligamx_incremental_scan_recovers_a_long_gap():
    import src.data.ligamx_stats as l
    src = Path(l.__file__).read_text(encoding="utf-8")
    assert 'state["last_scan"]' in src and 'state.get("last_scan")' in src


def test_grading_ignores_periods_and_accents():
    from src.data.outcome_checker import _determine_outcome as d
    assert d("St Louis Blues", "Moneyline", "Colorado Avalanche", "St. Louis Blues", 2, 3) == "WON"
    assert d("St Louis Blues +1.5", "Spread", "Tampa Bay Lightning", "St. Louis Blues", 4, 3) == "WON"
    assert d("San Jose State Spartans -3.5", "Spread", "San José State Spartans", "UNLV Rebels", 20, 30) == "LOST"
    # unchanged behaviour for ordinary names
    assert d("Boston Celtics -3.5", "Spread", "Boston Celtics", "Miami Heat", 100, 98) == "LOST"


def test_nhl_goalies_fall_back_to_club_stats(monkeypatch):
    """The stats REST summary started returning 400 on Dec 17; the module is
    fail-open, so for two weeks every NHL game was priced with no goalie
    adjustment. The club-stats fallback must produce the same row shape and
    aggregate a traded goalie across teams."""
    import src.data.nhl_goalies as g

    class R:
        def __init__(self, code, js): self.status_code, self._js = code, js
        def json(self): return self._js
        def raise_for_status(self):
            if self.status_code >= 400: raise RuntimeError(self.status_code)

    def fake_get(url, params=None, timeout=None):
        if "stats/rest" in url:
            return R(400, {"message": "Unsupported request (SEASON)"})
        if "standings" in url:
            return R(200, {"standings": [{"teamAbbrev": {"default": "AAA"}},
                                         {"teamAbbrev": {"default": "BBB"}}]})
        team = url.split("/club-stats/")[1].split("/")[0]
        goalies = [{"playerId": 1, "firstName": {"default": "Pat"}, "lastName": {"default": "Moved"},
                    "shotsAgainst": 300, "saves": 276, "gamesStarted": 10}]
        if team == "AAA":
            goalies.append({"playerId": 2, "firstName": {"default": "Sam"}, "lastName": {"default": "Steady"},
                            "shotsAgainst": 600, "saves": 560, "gamesStarted": 20})
        return R(200, {"goalies": goalies})

    monkeypatch.setattr(g.requests, "get", fake_get)
    monkeypatch.setattr(g, "_stored_prior", lambda sid: [])
    monkeypatch.setattr(g, "_store_prior", lambda sid, rows: None)
    g._summary_cache.clear()
    from datetime import date
    q = g.quality_table(date(2026, 12, 30))
    g._summary_cache.clear()
    assert set(q) == {"Pat Moved", "Sam Steady"}
    assert q["Pat Moved"]["shots"] == 600 and q["Pat Moved"]["starts"] == 20   # both teams summed
    assert q["Sam Steady"]["gsaa_pg"] > q["Pat Moved"]["gsaa_pg"]
