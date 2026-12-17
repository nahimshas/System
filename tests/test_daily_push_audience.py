"""Dec 17 2026 (user): the morning picks-ready and nightly debrief pushes go
to every subscribed phone; the tab bells only gate game pushes."""
import re


def test_daily_pushes_ignore_the_bells():
    src = open("notifications-worker/src/worker.js").read()
    body = re.search(r"function shouldSend\(prefs, context\) \{(.*?)\n\}", src, re.S).group(1)
    assert "if (context.isPicksReady) return true;" in body
    # both daily pushes use that context
    assert src.count("}, { isPicksReady: true }, env);") >= 3
