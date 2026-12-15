"""Checked-bet push notifications (Dec 12 2026, user request).

The user checks the 2–4 cards he actually bet and wants a push for every event
on THOSE bets (notifications-worker/src/tracking.js). These tests replay games
through the tracker's pure step functions and pin the user's rules:

  * props push on every stat change, then go quiet once decided mid-game;
  * yardage is never decided mid-game (a loss of yards can drop it back);
  * hockey/soccer/football game bets push every score;
  * basketball game bets do NOT push every basket — only start, quarter ends,
    a total clinching, the final, and debounced + rate-limited flips;
  * the worker reads a player's number exactly as the PWA does (parity test).
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_prop_hit_rate import _JS_PATH, _js_func

ROOT = Path(__file__).resolve().parents[1]
TRACKING = ROOT / "notifications-worker" / "src" / "tracking.js"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _node(script: str):
    full = f"import * as T from {json.dumps(TRACKING.as_uri())};\n{script}"
    out = subprocess.run(["node", "--input-type=module", "-e", full],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _game(state, home=0, away=0, period=1, clock="12:00", name="STATUS_IN_PROGRESS", detail=""):
    return {"state": state, "name": name, "detail": detail or f"{clock} - {period}",
            "period": period, "clock": clock,
            "home": {"abbr": "PHI", "score": home}, "away": {"abbr": "ORL", "score": away}}


def _replay(bet, steps, kind="prop"):
    """steps: list of (game, stat, now_ms). Returns the pushes per step."""
    return _node(
        f"const bet={json.dumps(bet)}; const steps={json.dumps(steps)};"
        "let st={}; const out=[];"
        "for (const [g, stat, now] of steps) {"
        f"  const r = {'T.stepProp(bet, st, g, stat, now)' if kind == 'prop' else 'T.stepGame(bet, st, g, now)'};"
        "  st = r.state; out.push(r.msgs.map(m => m.title + ' | ' + m.body)); }"
        "console.log(JSON.stringify(out));")


PROP_YES = {"key": "P|NBA|carter|reb|Yes|6", "kind": "prop", "sport": "NBA", "path": "basketball/nba",
            "player": "Wendell Carter Jr.", "propType": "Rebounds Over", "side": "Yes", "rung": 6,
            "label": "Wendell Carter Jr. 6+ rebounds"}


class TestProps:
    def test_every_change_then_quiet_once_hit(self):
        live = lambda n: _game("in", 10, 8, 2, "5:00")
        out = _replay(PROP_YES, [
            [_game("pre"), None, 0],
            [live(0), 0, 60_000],         # tip-off
            [live(0), 2, 120_000],
            [live(0), 2, 180_000],        # no change -> no push
            [live(0), 4, 240_000],
            [live(0), 6, 300_000],        # HIT
            [live(0), 7, 360_000],        # decided -> quiet
            [_game("post", 99, 90), 9, 9_000_000],   # final -> still quiet
        ])
        assert [len(x) for x in out] == [0, 1, 1, 0, 1, 1, 0, 0]
        assert "Game started" in out[1][0]
        assert "needs 4 more" in out[2][0]
        assert "needs 2 more" in out[4][0]
        assert out[5][0].startswith("✅") and "HIT" in out[5][0]

    def test_no_side_lost_mid_game_then_quiet(self):
        bet = {**PROP_YES, "key": "P|NHL|eberle", "sport": "NHL", "path": "hockey/nhl",
               "player": "Jordan Eberle", "propType": "Points Over", "side": "No", "rung": 2,
               "label": "Jordan Eberle under 2 points"}
        g = _game("in", 1, 1, 2, "10:00")
        out = _replay(bet, [[_game("pre"), None, 0], [g, 0, 1], [g, 1, 2], [g, 2, 3], [g, 3, 4],
                            [_game("post", 3, 2), 3, 5]])
        assert [len(x) for x in out] == [0, 1, 1, 1, 0, 0]
        assert "one more and it is lost" in out[2][0]
        assert out[3][0].startswith("❌") and "LOST" in out[3][0]

    def test_no_side_that_held_reports_at_the_final(self):
        bet = {**PROP_YES, "side": "No", "rung": 2, "sport": "NHL", "path": "hockey/nhl",
               "propType": "Points Over", "label": "x under 2 points"}
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in"), 0, 1], [_game("post", 2, 1), 1, 2]])
        assert out[-1] and out[-1][0].startswith("✅") and "Final: 1" in out[-1][0]

    def test_yards_are_never_decided_mid_game(self):
        """User, Dec 12: a back can be tackled behind the line and drop back
        under — over 50 rushing yards in the 3rd quarter is not a win yet."""
        bet = {**PROP_YES, "sport": "NFL", "path": "football/nfl", "player": "Rhamondre Stevenson",
               "propType": "Rushing Yards Over", "side": "Yes", "rung": 50, "label": "x 50+ rushing yards"}
        g = _game("in", 7, 3, 3, "8:00")
        out = _replay(bet, [[_game("pre"), None, 0], [g, 0, 1], [g, 40, 2], [g, 52, 3], [g, 47, 4],
                            [_game("post", 17, 10), 47, 5]])
        assert "over the line for now" in out[3][0] and "HIT" not in out[3][0]
        assert out[4] and "needs 3 more" in out[4][0]           # dropped back under: still reported
        assert out[5][0].startswith("❌") and "MISS" in out[5][0]  # settled only at the final

    def test_checked_mid_game_starts_quietly(self):
        g = _game("in", 50, 48, 3, "6:00")
        out = _replay(PROP_YES, [[g, 4, 1], [g, 4, 2], [g, 5, 3]])
        assert [len(x) for x in out] == [0, 0, 1]

    def test_checked_after_it_already_hit_stays_quiet(self):
        g = _game("in", 50, 48, 3, "6:00")
        out = _replay(PROP_YES, [[g, 8, 1], [g, 9, 2], [_game("post"), 10, 3]])
        assert [len(x) for x in out] == [0, 0, 0]

    def test_dnp_at_the_final(self):
        out = _replay(PROP_YES, [[_game("pre"), None, 0], [_game("post", 100, 90), None, 1]])
        assert "DNP" in out[-1][0]


def _gbet(market, path="hockey/nhl", **kw):
    b = {"key": f"G|{market}", "kind": "game", "path": path, "market": market,
         "pick": "Philadelphia Flyers", "pickSide": "home", "label": "Flyers ML"}
    b.update(kw)
    return b


class TestGameBets:
    def test_hockey_pushes_every_goal(self):
        out = _replay(_gbet("Moneyline"), [
            [_game("pre"), None, 0], [_game("in", 0, 0), None, 1], [_game("in", 1, 0), None, 2],
            [_game("in", 1, 0), None, 3], [_game("in", 1, 1), None, 4],
            [_game("post", 2, 1), None, 5]], kind="game")
        assert [len(x) for x in out] == [0, 1, 1, 0, 1, 1]
        assert "Leading by 1" in out[2][0] and "Tied" in out[4][0]
        assert out[5][0].startswith("✅") and "WON" in out[5][0]

    def test_soccer_draw_on_a_team_pick_is_a_loss(self):
        out = _replay(_gbet("Moneyline", path="soccer/usa.1"),
                      [[_game("pre"), None, 0], [_game("post", 1, 1), None, 1]], kind="game")
        assert "LOST" in out[-1][0]

    def test_basketball_does_not_push_every_basket(self):
        bet = _gbet("Spread", path="basketball/nba", line=-2.5, label="76ers -2.5")
        steps = [[_game("pre"), None, 0], [_game("in", 0, 0, 1, "12:00"), None, 60_000]]
        # 20 minutes of scoring with PHI always covering: no pushes at all.
        for i in range(20):
            period, clock = (1, f"{11 - i}:00") if i < 6 else (2, f"{11 - (i - 6) // 2}:00")
            steps.append([_game("in", 10 + 2 * i, 5 + 2 * i, period, clock), None, 120_000 + i * 60_000])
        out = _replay(bet, steps, kind="game")
        assert sum(len(x) for x in out[2:]) == 0

    def test_flip_needs_to_hold_and_is_rate_limited(self):
        bet = _gbet("Moneyline", path="basketball/nba")
        M = 60_000
        lead = lambda t: [_game("in", 20, 10, 2, "8:00"), None, t]
        trail = lambda t: [_game("in", 20, 24, 2, "7:00"), None, t]
        out = _replay(bet, [
            [_game("pre"), None, 0], [_game("in", 0, 0, 1), None, 1 * M],
            lead(2 * M),                        # ahead (silent: the first real state)
            trail(3 * M),                       # one tick behind: not confirmed
            lead(4 * M),                        # back ahead: candidate dropped
            trail(5 * M), trail(6 * M),         # held two checks -> FLIP push
            lead(7 * M), lead(8 * M),           # flips back within 8 min -> silent
            trail(9 * M), trail(10 * M),        # silent again (cooldown)
            lead(20 * M), lead(21 * M),         # cooldown over -> push
        ], kind="game")
        flips = [i for i, x in enumerate(out) if x and "🔄" in x[0]]
        assert flips == [6, 12], out
        assert "Now losing" in out[6][0] and "Now winning" in out[12][0]

    def test_late_game_flips_use_the_short_cooldown(self):
        bet = _gbet("Moneyline", path="basketball/nba")
        M = 60_000
        a = lambda t: [_game("in", 90, 88, 4, "3:10"), None, t]
        b = lambda t: [_game("in", 90, 92, 4, "2:30"), None, t]
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in", 0, 0, 1), None, M],
                            a(2 * M), b(3 * M), b(4 * M), a(5 * M), a(7 * M)], kind="game")
        flips = [i for i, x in enumerate(out) if x and "🔄" in x[0]]
        assert flips == [4, 6]

    def test_quarter_end_push_once(self):
        bet = _gbet("Spread", path="basketball/nba", line=-2.5, label="76ers -2.5")
        q = [_game("in", 30, 25, 1, "0.0", name="STATUS_END_PERIOD", detail="End of 1st"), None]
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in"), None, 1], q + [2], q + [3]], kind="game")
        assert len(out[2]) == 1 and "End of 1st" in out[2][0] and "Covering by 2.5" in out[2][0]
        assert out[3] == []

    def test_end_of_4th_is_silent_unless_tied(self):
        # Dec 14 2026: "End of 4th" arrived two minutes before "WON" with the
        # same score. A decided regulation end is the final; a tie means OT.
        bet = _gbet("Moneyline", path="basketball/nba", label="Boston Celtics ML")
        end4 = lambda h, a: [_game("in", h, a, 4, "0.0", name="STATUS_END_PERIOD", detail="End of 4th"), None]
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in"), None, 1],
                            end4(134, 103) + [2], [_game("post", 134, 103), None, 3]], kind="game")
        assert out[2] == [] and out[3] and "WON" in out[3][0]
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in"), None, 1],
                            end4(110, 110) + [2]], kind="game")
        assert len(out[2]) == 1 and "End of 4th" in out[2][0]

    def test_total_clinch_mid_game_then_quiet(self):
        bet = _gbet("Total", path="basketball/nba", line=220.5, over=True, label="Over 220.5")
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in"), None, 1],
                            [_game("in", 111, 110, 4, "3:00"), None, 2],
                            [_game("in", 115, 112, 4, "1:00"), None, 3],
                            [_game("post", 118, 112), None, 4]], kind="game")
        assert out[2] and "WON" in out[2][0]
        assert out[3] == [] and out[4] == []


class TestParity:
    """The worker's propStat must read the same number as the PWA's
    propLiveStat on the same box score."""

    def _page_funcs(self):
        src = open(ROOT / _JS_PATH, encoding="utf-8").read()
        parts = []
        for var in ("PROP_NAME_SUFFIX", "MLB_PITCHING_MARKERS", "MLB_K_KEYS"):
            i = src.index("var " + var)
            parts.append(src[i:src.index(";", i) + 1])
        for var in ("PROP_STAT_KEY", "PROP_STAT_KEY_BY_SPORT"):
            i = src.index("var " + var + " = {")
            parts.append(_js_func_obj(src, i))
        for f in ("stripAccents", "propNameKey", "propTranslit", "propResolveName", "propBoxTarget",
                  "getSummedPlayerStat", "getNbaPlayerStat", "getMlbBatterHits",
                  "getMlbBatterAllStats", "getMlbPitcherKs", "propLiveStat"):
            parts.append(_js_func(src, f))
        return "\n".join(parts)

    def test_same_number_on_every_prop_family(self):
        nba = {"boxscore": {"players": [{"statistics": [{
            "keys": ["minutes", "points", "rebounds", "assists", "steals", "blocks",
                     "threePointFieldGoalsMade-threePointFieldGoalsAttempted"],
            "athletes": [
                {"athlete": {"displayName": "Wendell Carter Jr."}, "stats": ["30", "12", "11", "2", "1", "0", "1-3"]},
                {"athlete": {"displayName": "Luka Dončić"}, "stats": ["36", "31", "9", "10", "2", "1", "4-11"]},
                {"athlete": {"displayName": "Scottie Barnes"}, "didNotPlay": True, "stats": []},
                {"athlete": {"displayName": "Harrison Barnes"}, "stats": ["20", "8", "3", "1", "0", "0", "2-4"]},
            ]}]}]}}
        nhl = {"boxscore": {"players": [{"statistics": [
            {"keys": ["goals", "assists", "shotsTotal"], "athletes": [
                {"athlete": {"displayName": "Jordan Eberle"}, "stats": ["1", "1", "4"]}]},
            {"keys": ["saves", "goalsAgainst"], "athletes": [
                {"athlete": {"displayName": "Joey Daccord"}, "stats": ["31", "2"]}]}]}]}}
        nfl = {"boxscore": {"players": [{"statistics": [
            {"name": "rushing", "keys": ["rushingAttempts", "rushingYards", "rushingTouchdowns"], "athletes": [
                {"athlete": {"displayName": "Rhamondre Stevenson"}, "stats": ["14", "61", "1"]}]},
            {"name": "receiving", "keys": ["receptions", "receivingYards", "receivingTouchdowns"], "athletes": [
                {"athlete": {"displayName": "Rhamondre Stevenson"}, "stats": ["3", "22", "0"]},
                {"athlete": {"displayName": "Mack Hollins"}, "stats": ["4", "52", "0"]}]}]}]}}
        mlb = {"boxscore": {"players": [{"statistics": [
            {"keys": ["atBats", "runs", "hits", "rbi", "homeRuns", "doubles", "triples"], "athletes": [
                {"athlete": {"displayName": "Aaron Judge"}, "stats": ["4", "2", "2", "3", "1", "1", "0"]}]},
            {"keys": ["fullInnings.partInnings", "hits", "strikeouts", "ERA"], "athletes": [
                {"athlete": {"displayName": "Gerrit Cole"}, "stats": ["6.0", "4", "9", "3.10"]}]}]}]}}
        cases = [
            (nba, "NBA", "Wendell Carter Jr.", "Rebounds Over"),
            (nba, "NBA", "Wendell Carter Jr", "Points Over"),
            (nba, "NBA", "Luka Doncic", "Assists Over"),
            (nba, "NBA", "Luka Doncic", "Double Double"),
            (nba, "NBA", "Luka Dončić", "Threes Over"),
            (nba, "NBA", "Scottie Barnes", "Points Over"),      # scratched: null, never Harrison's 8
            (nba, "NBA", "Nobody Here", "Steals Over"),
            (nhl, "NHL", "Jordan Eberle", "Points Over"),
            (nhl, "NHL", "Jordan Eberle", "Goals Over"),
            (nhl, "NHL", "Joey Daccord", "Saves Over"),
            (nfl, "NFL", "Rhamondre Stevenson", "Rush + Rec Yards Over"),
            (nfl, "NFL", "Rhamondre Stevenson", "Touchdowns Over"),
            (nfl, "NFL", "Mack Hollins", "Receiving Yards Over"),
            (nfl, "NFL", "Mack Hollins", "Rushing Yards Over"),  # in the box, no carries: a real 0
            (mlb, "MLB", "Aaron Judge", "Total Bases Over"),
            (mlb, "MLB", "Aaron Judge", "HRR Over"),
            (mlb, "MLB", "Aaron Judge", "Hits Over"),
            (mlb, "MLB", "Aaron Judge", "Home Runs Over"),
            (mlb, "MLB", "Gerrit Cole", "Strikeouts Over"),
        ]
        page = subprocess.run(
            ["node", "-e", self._page_funcs() + f"\nconst C={json.dumps(cases)};"
             "console.log(JSON.stringify(C.map(([s,sp,p,t]) => propLiveStat(s,p,t,sp).stat)))"],
            capture_output=True, text=True, timeout=30)
        assert page.returncode == 0, page.stderr
        page_vals = json.loads(page.stdout)
        worker_vals = _node(f"const C={json.dumps(cases)};"
                            "console.log(JSON.stringify(C.map(([s,sp,p,t]) => T.propStat(s,sp,p,t))))")
        assert worker_vals == page_vals
        # and the numbers themselves are right (spot checks)
        assert page_vals[0] == 11 and page_vals[3] == 2 and page_vals[5] is None
        assert page_vals[10] == 83 and page_vals[13] == 0 and page_vals[14] == 6


def _js_func_obj(src, i):
    """`var X = { ... };` starting at i, braces balanced."""
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1] + ";"
    raise AssertionError("unbalanced")


class TestWiring:
    def test_tracking_runs_before_the_picks_gate_and_is_isolated(self):
        w = (ROOT / "notifications-worker" / "src" / "worker.js").read_text()
        t = w.index("await runTracking(")
        gate = w.index("const raw = await env.PICKS_STORE.get(`picks:${isoDate}`);")
        assert t < gate, "tracking must not wait on today's picks (props/alt lines are not in KV)"
        block = w[w.rindex("try {", 0, t):gate]
        assert "catch (e)" in block, "a tracking error must never stop the rest of the cron"

    def test_tracked_phones_skip_the_duplicate_broadcast(self):
        w = (ROOT / "notifications-worker" / "src" / "worker.js").read_text()
        assert w.count("trackedBy(pick)") == 4      # LIVE + WON + LOST + FINAL

    def test_state_is_written_before_any_push(self):
        """A failed write (e.g. the free-tier daily limit) must make tracking
        quiet, never repeat the same push every minute."""
        t = TRACKING.read_text()
        body = t[t.index("export async function runTracking"):]
        assert body.index("PICKS_STORE.put(STATE_KEY") < body.index("await sendPush(")

    def test_page_dedupe_key_matches_the_worker(self):
        page = (ROOT / "src/report/templates/report_spa.html").read_text()
        assert "var dedupe = [sport, _n(home), _n(away), _n(betType), _n(pick)].join('|');" in page
        out = _node("console.log(JSON.stringify(T.pickDedupeKey('nba','Boston Celtics','San Antonio Spurs','Spread','Boston Celtics -4.5')))")
        assert out == "NBA|bostonceltics|sanantoniospurs|spread|bostonceltics45"

    def test_espn_path_is_derived_from_the_espn_map(self):
        js = (ROOT / _JS_PATH).read_text()
        fn = js[js.index("window.__trackInfo = function"):js.index("// ── Apply live state to a parlay card")]
        assert "ESPN[sport]" in fn and not re.search(r'"(NBA|NHL|NFL|MLB)"', fn)


class TestTrackingTab:
    """Dec 12 2026 (user): a TRACKING tab that appears while anything is
    checked, disappears when nothing is, sorted earliest start first."""

    page = (ROOT / "src/report/templates/report_spa.html").read_text()

    def test_tab_is_automatic_not_a_pref(self):
        assert '{ key:"tracking"' in self.page
        assert "if (AUTO_TABS[m.key]) return AUTO_TABS[m.key]();" in self.page
        assert "if (AUTO_TABS[m.key]) return;          // Tracking shows itself" in self.page

    def test_copies_never_count_twice(self):
        """Every tally finds cards by data-* attributes on the card itself, so
        the display copies must carry none — or Today's profit, prop accuracy
        and the alt-line record would count a tracked bet twice."""
        fn = self.page[self.page.index("function displayCopy"):self.page.index("function placeholderCard")]
        assert "a.name.indexOf('data-') === 0" in fn and "removeAttribute" in fn

    def test_sorted_by_start_time(self):
        fn = self.page[self.page.index("function renderTrackingTab"):self.page.index("function afterTrackChange")]
        assert "Date.parse(a.bet.commence)" in fn and "Date.parse(b.bet.commence)" in fn
        # live first, then upcoming, ended games last (user, Dec 12)
        assert "var RANK = { live: 0, pre: 1, final: 2 };" in fn

    def test_live_badge_works_on_copies(self):
        fn = self.page[self.page.index("function displayCopy"):self.page.index("function placeholderCard")]
        assert "if (state === 'live') c.setAttribute('data-game-live', '1');" in fn

    def test_cleared_by_the_morning_run_not_by_a_code_only_deploy(self):
        """User, Dec 12: checked bets clear when the morning run publishes a new
        report date, never on a code-only deploy (same date) or by clock time."""
        page = self.page
        i = page.index("window.__trackedBets = function")
        end = page.index("return t;\n  };", i)
        fn = page[i:end + len("return t;\n  };")]
        js = ("var store={};var localStorage={getItem:k=>store[k]||null,setItem:(k,v)=>{store[k]=v}};"
              "var window={};" + fn.replace("window.__trackedBets", "window.__trackedBets") +
              "var now=Date.now(), old=new Date(now-20*3600e3).toISOString();"
              "store.trackedBets=JSON.stringify({a:{reportDate:'2026-12-12',commence:old},"
              "b:{reportDate:'2026-12-11',commence:old}});"
              "window._reportDate='2026-12-12'; var same=Object.keys(window.__trackedBets());"
              "window._reportDate='2026-12-13'; var next=Object.keys(window.__trackedBets());"
              "console.log(JSON.stringify([same,next]))")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr
        same, nxt = json.loads(out.stdout)
        assert same == ["a"]          # same report date: kept, even 20h after its start
        assert nxt == []              # new morning report: everything clears
        assert page.count("reportDate: window._reportDate") == 2

    def test_copies_turn_green_or_red_when_settled(self):
        fn = self.page[self.page.index("function displayCopy"):self.page.index("function placeholderCard")]
        assert "c.setAttribute('data-trk-result', res)" in fn
        assert '.trk-copy[data-trk-result="WON"]' in self.page
        # the colour attribute must not be one any tally reads
        js = (ROOT / "src/report/templates/_report_js.html").read_text()
        assert "data-trk-result" not in js


class TestCpuBudget:
    """Dec 12 2026: every cron run was killed with exceededCpu once five games
    were live, and a killed run saves nothing — so ALL pushes stopped."""

    def test_decided_games_are_not_fetched_and_reads_are_capped(self):
        out = _node("""
const mk=()=>{const m=new Map();return{get:async k=>m.get(k)??null,put:async(k,v)=>{m.set(k,v)},m}};
const env={PICKS_STORE:mk(),SUBSCRIPTIONS:mk()};
const now=Date.parse('2026-12-13T01:00:00Z'), c='2026-12-13T00:30Z';
const t=new Map(); const st={};
for (let i=0;i<6;i++){ const b={kind:'game',key:'G'+i,path:'hockey/nhl',eventId:String(100+i),commence:c};
  t.set(b.key,{bet:b,subs:[]}); }
st.G0={s:{done:true},ts:now};
env.PICKS_STORE.m.set('trk:state',JSON.stringify(st));
const urls=[]; globalThis.fetch=async u=>{urls.push(String(u)); return {ok:false}};
await T.runTracking(env,t,async()=>true,now);
console.log(JSON.stringify(urls.map(u=>u.match(/event=(\\d+)/)[1])));
""")
        assert len(out) == 3                      # MAX_EVENTS_PER_RUN
        assert "100" not in out                   # every bet on it decided

    def test_tracking_and_regular_pushes_take_turns(self):
        w = (ROOT / "notifications-worker/src/worker.js").read_text()
        assert "const trackingTurn = minute % 2 === 0;" in w
        assert "if (trackingTurn && tracked.size) await runTracking(" in w
        assert "  if (trackingTurn) return;" in w
        assert w.index("if (trackingTurn) return;") < w.index("const raw = await env.PICKS_STORE.get(`picks:${isoDate}`);")
        assert "runCron(env, event.scheduledTime)" in w


class TestStaleReads:
    """Dec 12 2026 (user): "4 rebounds" arrived, then minutes later "3
    rebounds". ESPN's caches disagree for a minute; a drop is never pushed."""

    def test_stat_drop_is_not_pushed_and_next_real_change_is(self):
        g = _game("in", 30, 28, 2, "6:00")
        out = _replay(PROP_YES, [[_game("pre"), None, 0], [g, 0, 1], [g, 4, 2],
                                 [g, 3, 3],      # stale copy -> silent
                                 [g, 4, 4],      # back to the real number -> silent
                                 [g, 5, 5]])     # real change -> push
        assert [len(x) for x in out] == [0, 1, 1, 0, 0, 1]
        assert "5 rebounds" in out[5][0]

    def test_real_correction_is_adopted_silently(self):
        g = _game("in", 30, 28, 2, "6:00")
        out = _replay(PROP_YES, [[_game("pre"), None, 0], [g, 0, 1], [g, 4, 2],
                                 [g, 3, 3], [g, 3, 4],   # two reads agree -> adopted, no push
                                 [g, 4, 5]])             # the next rebound still pushes
        assert [len(x) for x in out] == [0, 1, 1, 0, 0, 1]

    def test_hockey_score_going_down_is_not_pushed(self):
        bet = {"key": "G|NHL|fla", "kind": "game", "sport": "NHL", "path": "hockey/nhl",
               "market": "moneyline", "pick": "Philadelphia", "pickSide": "home", "label": "x ML"}
        out = _replay(bet, [[_game("pre"), None, 0], [_game("in", 0, 0), None, 1],
                            [_game("in", 2, 1), None, 2], [_game("in", 1, 1), None, 3],
                            [_game("in", 2, 1), None, 4], [_game("in", 3, 1), None, 5]], kind="game")
        assert [len(x) for x in out] == [0, 1, 1, 0, 0, 1]


def test_tracking_copies_keep_their_blink_phase():
    """Dec 12 2026 (user): the live blink cut off every few pulses because the
    copies are re-made every 4s. Each copy now starts at the clock's phase."""
    page = (ROOT / "src/report/templates/report_spa.html").read_text()
    assert "c.style.setProperty('--trk-phase', -(Date.now() % 21000) + 'ms');" in page
    assert ".trk-copy, .trk-copy * { animation-delay: var(--trk-phase, 0s) !important; }" in page
    import re
    for d in re.findall(r"animation:\s*(?:dotPulse|live-border-pulse)\s+([\d.]+)s", page):
        assert (21000 / (float(d) * 1000)).is_integer(), d
