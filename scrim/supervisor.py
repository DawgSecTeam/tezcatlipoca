import time

from scrim import core
from scrim.core import log


class WorkerDiedError(RuntimeError):
    pass


# a worker parked mid-cycle must be joined, not abandoned — capture/teardown would write into
# (and destroy infra under) a live cycle. One full CYCLE_TIMEOUT + slack is the worst case.
WORKER_JOIN_BUDGET = core.CYCLE_TIMEOUT + 120

# joining by the full budget pushes capture a whole cycle past the deadline; past it, joins
# get only what is left of the window plus this grace.
EVENT_END_GRACE = 120


def dead_workers(threads, reported):
    return [t for t in threads if not t.is_alive() and t not in reported]


def join_workers(threads, budget=None):
    budget = WORKER_JOIN_BUDGET if budget is None else budget
    deadline = time.time() + budget
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.time()))
    return [t for t in threads if t.is_alive()]


def supervise_workers(threads, deadline, stop, poll=60, t0=None):
    reported = []
    try:
        while time.time() < deadline:
            # never sleep past the deadline: an overrun is event time the deliverables lose
            time.sleep(min(poll, max(0.0, deadline - time.time())))
            for t in dead_workers(threads, reported):
                when = f" at T+{int((time.time() - t0) // 60)}min" if t0 else ""
                reported.append(t)
                log(f"ERROR: worker thread {t.name!r} DIED{when} — whatever it was "
                    f"supervising is now unattended")
    finally:
        stop.set()
        budget = min(WORKER_JOIN_BUDGET,
                     max(0.0, deadline - time.time()) + EVENT_END_GRACE)
        for t in join_workers(threads, budget=budget):
            log(f"ERROR: worker thread {t.name!r} did not stop within "
                f"{budget:.0f}s of the event window closing — capture/teardown "
                f"would have raced it")
            reported.append(t)
    return reported
