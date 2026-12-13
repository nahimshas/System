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
    chain = blk[blk.index("fetch(item.url"):]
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
