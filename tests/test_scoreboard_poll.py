"""The PWA's live-score poll must never let one stalled request freeze every card.

Dec 13 2026: a second phone (in Mexico) showed every game as "not started"
while its pushes, sent by the worker, arrived on time. onFetch re-renders only
after ALL scoreboard sources answer, so one request that never settled blocked
the whole page. Each source now settles exactly once, or empty on a timeout.
"""
import re
from pathlib import Path

JS = Path(__file__).resolve().parents[1] / "src/report/templates/_report_js.html"
SPA = Path(__file__).resolve().parents[1] / "src/report/templates/report_spa.html"


def _poll_block():
    src = JS.read_text()
    start = src.index("_sources.forEach(function (item) {")
    return src[start - 1500:start + 1500]


def test_each_source_has_a_timeout():
    blk = _poll_block()
    assert re.search(r"SOURCE_TIMEOUT_MS\s*=\s*\d+", blk)
    assert "setTimeout(" in blk and "settle([])" in blk


def test_each_source_settles_once():
    blk = _poll_block()
    assert "if (settled) return;" in blk
    # no direct onFetch from the fetch chain — only through settle()
    chain = blk[blk.index("espnFetch(item.url"):]
    chain = chain[:chain.index("});\n    });") + 1]
    assert "onFetch(" not in chain


def test_prop_bet_line_matches_player_name_size():
    css = SPA.read_text()
    m = re.search(r"\.card-pick\s*\{[^}]*font-size:\s*([\d.]+rem)", css)
    p = re.search(r"\.prop-card \.card-game\s*\{([^}]*)\}", css)
    assert m and p
    assert m.group(1) in p.group(1) and "var(--text)" in p.group(1)


def test_poll_skips_background_and_overlapping_rounds():
    blk = _poll_block()
    assert "document.hidden || _inFlight" in blk
    src = JS.read_text()
    gate = src[src.index("function onFetch(events)"):]
    gate = gate[:gate.index("// Update all bet cards")]
    assert "_inFlight = false" in gate
    assert 'if (!document.hidden) refresh();' in src


def test_only_leagues_with_cards_are_polled():
    src = JS.read_text()
    fn = src[src.index("function _sourcesForPage()"):]
    fn = fn[:fn.index("function refresh()")]
    # derived from the cards and parlay legs, with poll-everything fallback
    assert "data-legs" in fn and "ESPN[sp]" in fn
    assert "if (!any) return SCOREBOARD_SOURCES;" in fn
    # no hand-written sport names
    import re as _re
    assert not _re.search(r'"(NBA|NHL|NFL|MLB|CFB|MLS|WNBA|WC|LIGAMX)"', fn)


# ── ESPN relay fallback (Dec 13 2026: hotel Wi-Fi in Mexico could not reach ESPN) ──

import json
import shutil
import subprocess

WORKER = Path(__file__).resolve().parents[1] / "notifications-worker/src/worker.js"


def test_every_espn_site_read_goes_through_espnFetch():
    src = JS.read_text()
    helper_end = src.index("window.__espnFetch = espnFetch;")
    rest = src[helper_end:]
    # no bare fetch( of a site.api.espn.com URL or of a variable holding one
    for m in re.finditer(r"(?<![A-Za-z_.])fetch\(", rest):
        line = rest[m.start():rest.index("\n", m.start())]
        assert "sports.core.api.espn.com" in line, "bare fetch outside espnFetch: " + line


def _run_espnfetch(direct_behaviour):
    """Run the real espnFetch helper in node with a mocked fetch."""
    if not shutil.which("node"):
        import pytest
        pytest.skip("node not installed")
    src = JS.read_text()
    a = src.index("  var _ESPN_SITE  =")
    b = src.index("  window.__espnFetch = espnFetch;")
    helper = src[a:b]
    script = """
const calls = [];
const store = {};
global.sessionStorage = { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; } };
global.fetch = (url, opts) => {
  calls.push(url);
  if (url.startsWith('https://site.api.espn.com/')) {
    if (%(beh)s === 'hang') return new Promise((res, rej) => {
      if (opts && opts.signal) opts.signal.addEventListener('abort', () => rej(new Error('aborted')));
    });
    if (%(beh)s === 'error') return Promise.reject(new TypeError('Load failed'));
    return Promise.resolve({ ok: true, via: 'direct' });
  }
  return Promise.resolve({ ok: true, via: 'relay' });
};
%(helper)s
_ESPN_DIRECT_MS = 50;
(async () => {
  const u = 'https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard?dates=20261213';
  const r1 = await espnFetch(u);
  const r2 = await espnFetch(u);
  console.log(JSON.stringify({ r1: r1.via, r2: r2.via, calls, sticky: store.espn_via_relay || null }));
})();
""" % {"beh": json.dumps(direct_behaviour), "helper": helper}
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_direct_ok_never_touches_relay():
    r = _run_espnfetch("ok")
    assert r["r1"] == r["r2"] == "direct" and r["sticky"] is None
    assert all("workers.dev" not in c for c in r["calls"])


def test_blocked_network_falls_back_and_stays_on_relay():
    for beh in ("hang", "error"):
        r = _run_espnfetch(beh)
        assert r["r1"] == "relay" and r["r2"] == "relay" and r["sticky"] == "1", (beh, r)
        relay = [c for c in r["calls"] if "workers.dev" in c]
        assert relay[0] == ("https://picks-notifications.nahimshas.workers.dev/espn/"
                            "hockey/nhl/scoreboard?dates=20261213")
        # after the first failure the direct URL is not tried again this session
        assert sum(1 for c in r["calls"] if "site.api.espn.com" in c) == 1


def test_worker_relay_is_allowlisted_and_streams():
    w = WORKER.read_text()
    fn = w[w.index("async function handleEspnRelay"):w.index("// ─── Main export")]
    assert "site.api.espn.com/apis/site/v2/sports/" in fn
    assert "ESPN_RELAY_PATH.test(rest)" in fn
    assert "JSON.parse" not in fn and ".json()" not in fn      # CPU: stream, never parse
    assert "pathname.startsWith('/espn/')" in w
    pat = re.search(r"const ESPN_RELAY_PATH = /(.+)/;", w).group(1)
    rx = re.compile(pat)
    assert rx.match("basketball/nba/scoreboard")
    assert rx.match("cricket/8048/scoreboard")
    assert rx.match("hockey/nhl/teams/12/roster")
    assert not rx.match("basketball/nba/news")
    assert not rx.match("../../x/scoreboard")


def test_prop_bet_bold_team_and_role_regular():
    html = SPA.read_text()
    assert re.search(r"\.prop-card \.prop-bet\s*\{[^}]*font-weight:\s*700", html)
    role = re.search(r"\.prop-role\s*\{([^}]*)\}", html).group(1)
    assert "font-weight: 400" in role and "var(--text)" in role and "0.95rem" in role
    assert '<span class="prop-bet">{{ prop.side }} {{ prop.market_line' in html
    # the team shortener must not flatten the bold span
    blk = html[html.index("document.querySelectorAll('.short-team')"):]
    blk = blk[:blk.index("});\n")]
    assert "textContent =" not in blk and "createTreeWalker" in blk
