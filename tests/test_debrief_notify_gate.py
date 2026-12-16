"""Dec 16 2026: delayed GitHub backup crons landed the next afternoon, sent the
day's one debrief notification for a mostly-pending debrief, and the real
10:46pm run then skipped as a duplicate. The notify step must hold off while
budget picks are pending outside the nightly window."""


def test_notify_step_waits_for_finished_debrief():
    wf = open(".github/workflows/results_snapshot.yml").read()
    step = wf[wf.index("name: Debrief push notification"):]
    assert "nightly = now_pt.hour >= 22 or now_pt.hour < 6" in step
    assert "if pending and not nightly:" in step
    # the gate sits BEFORE the KV dedupe/write, or it gates nothing
    assert step.index("if pending and not nightly:") < step.index("for chk_date in")
