import os
import threading

from artifacts_lib import artifacts_ops
from scrim import blue_agent
from scrim import blue_watchdog
from scrim import endpoints
from scrim import evidence
from scrim import red_c3rberus
from scrim import red_link
from scrim import red_watchdog
from scrim import run_manifest
from scrim import scoreboard_monitor
from scrim import supervisor
from scrim import teardown_stage
from scrim.core import CYCLE_TIMEOUT, log


def _resolved_blue_concurrency(args):
    return max(1, int(getattr(args, "blue_concurrency", None)
                      or os.environ.get("TEZ_BLUE_CONCURRENCY") or 1))


def _endpoint_gates(args, teams=None):
    teams = args.teams if teams is None else teams
    capacity = _resolved_blue_concurrency(args)
    gates, shared = {}, {}
    for n in range(1, teams + 1):
        key = endpoints.blue_ep(args, n)
        gates.setdefault(key, threading.Semaphore(capacity))
        shared[key] = shared.get(key, 0) + 1
    return gates, shared


def stage_run(args, creds, t0):
    stop = threading.Event()
    # Keyed by (URL, model) so teams on different models of one gateway don't serialize on one lock.
    endpoint_locks, shared = _endpoint_gates(args)
    capacity = _resolved_blue_concurrency(args)
    for (url, model), count in shared.items():
        if count > capacity:
            log(f"blue: {count} teams share {model} @ {url} with {capacity} concurrent "
                f"session(s) — TEZ_CYCLE_TIMEOUT={CYCLE_TIMEOUT}s over "
                f"{args.duration_min} min gives each ~{args.duration_min // count} min. "
                f"Give a team its own model, a larger --blue-concurrency, or a longer "
                f"window for a full rehearsal.")
    threads = []
    for n in range(1, args.teams + 1):
        threads.append(threading.Thread(target=blue_agent.blue_feed_loop, name=f"blue-feed-{n}",
                                        args=(n, args, creds, t0, stop,
                                              endpoint_locks[endpoints.blue_ep(args, n)],
                                              300.0 * (n - 1))))
    threads.append(threading.Thread(target=scoreboard_monitor.monitor_loop, name="monitor",
                                    args=(args, creds, t0, stop)))
    if getattr(args, "red_c3rberus", None):
        threads.append(threading.Thread(target=red_c3rberus.red_feed_loop,
                                        name="red-operator", args=(args, stop, t0)))
    if getattr(args, "blue_watchdog", False):
        threads.append(threading.Thread(target=blue_watchdog.blue_watchdog_loop, name="blue-watchdog",
                                        args=(args, creds, t0, stop)))
    # Deliberately NOT supervised: a dead watchdog must degrade protection, never raise WorkerDiedError.
    threading.Thread(target=red_watchdog.watch_loop, name="red-watchdog",
                     args=(args, stop), daemon=True).start()
    for t in threads:
        t.start()
    reported = supervisor.supervise_workers(threads, t0 + args.duration_min * 60, stop, t0=t0)
    if reported:
        raise supervisor.WorkerDiedError(
            "worker thread(s) stopped or hung during the event: "
            + ", ".join(t.name for t in reported)
            + " — that team's feed/monitoring was not running; treat the evidence as partial")


# Teardown MUST run even when a worker died; the failure is returned so main() exits non-zero after evidence is on disk.
def run_event_and_finish(args, creds, t0):
    failure = None
    try:
        stage_run(args, creds, t0)
    except supervisor.WorkerDiedError as e:
        failure = str(e)
    try:
        blue_agent.finalize_blue_narratives(args)
    except Exception as e:
        log(f"WARNING: blue narrative finalize failed: {e}")
    try:
        red_link.end_red_event(args)
    except Exception as e:                                   # noqa: BLE001
        log(f"WARNING: red event-end stop failed: {e}")
    run_manifest.record_phase(args.run_dir, args, "capture")
    try:
        evidence.stage_capture(args, creds)
    except Exception as exc:                                 # noqa: BLE001
        log(f"WARNING: final capture failed ({type(exc).__name__}: {exc}) — the run's "
            f"verdict will be marked INCOMPLETE; teardown continues")
    run_manifest.record_phase(args.run_dir, args, "teardown")
    teardown_stage.stage_teardown(args, creds)
    test_dir = getattr(args, "test_dir", None)
    if not test_dir:
        log("WARNING: no test folder on this run — test artifacts not finalized")
    else:
        try:
            result = artifacts_ops.finalize(test_dir)
            for warning in (result or {}).get("warnings") or []:
                log(f"WARNING: {warning}")
            log(f"test artifacts finalized: {test_dir}")
        except Exception as e:
            log(f"WARNING: could not finalize test artifacts in {test_dir}: {e}")
    return failure
