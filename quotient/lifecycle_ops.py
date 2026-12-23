import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import requests

from config.injects_config import injects_fingerprint, load_injects
from estate import state as estate_state
from estate.engine_setup import engine_ctx
from estate.state import _state_lock
from quotient.event_capture import end_event, login_scoring
from quotient.setup import create_injects


def load_state(comp_dir):
    return estate_state.load_flat(comp_dir)


def engine_base(args, comp_dir):
    ip = args.engine_ip
    if not ip:
        ip = engine_ctx(comp_dir)["scoring_engine_ip"]
        if not ip:
            sys.exit(f"ERROR: no engine management IP recorded in "
                     f"{estate_state.state_path(comp_dir)} — pass --engine-ip")
    host = ip if ip.startswith("http") else f"http://{ip}"
    return host.rstrip("/")


def scoring_password(args, state, comp_dir):
    pw = args.scoring_password or state.get("scoring_password")
    if pw:
        return pw
    creds = Path(comp_dir) / "credentials.txt"
    if creds.exists():
        for line in creds.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "scoring":
                return parts[1]
    sys.exit("ERROR: no scoring password (estate state / credentials.txt empty) — "
             "pass --scoring-password")


def login(base_url, password):
    try:
        return login_scoring(base_url, password)
    except RuntimeError as e:
        sys.exit(f"ERROR: {e} (the password lives in the estate state / credentials.txt; "
                 "override with --scoring-password)")


def engine_status(session, base_url):
    r = session.get(f"{base_url}/api/engine", timeout=10)
    r.raise_for_status()
    return r.json()


def utc_now_rfc3339():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Anchors inject windows at the recorded T0: using the caller's wall clock would slide every window by the repair delay on a start re-run after a crash.
def resolve_inject_times_at(injects, t0):
    try:
        base = datetime.strptime(t0, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        if t0:
            print(f"  WARNING: recorded T0 {t0!r} is unreadable — anchoring injects at now")
        base = datetime.now(timezone.utc)

    def stamp(minutes):
        return (base + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    for inj in injects:
        inj["open_time"] = stamp(inj.pop("open_offset_min", 0))
        inj["due_time"] = stamp(inj.pop("due_offset_min", 60))
        inj["close_time"] = stamp(inj.pop("close_offset_min", 90))
    return injects


# The live unit, not the state flag, decides whether a release is needed (a crash between the start and the flag write leaves the two out of sync); returns 1 when red cannot be proven attacking.
def release_held_red(state, label="START"):
    red_ip = (state.get("red") or {}).get("red_ip")
    armed = bool(state.get("red_loop_held") or state.get("red_deployed"))
    from estate.config import ssh_key_path
    from red import tlaloc_ops
    if not red_ip:
        if state.get("red_loop_held"):
            print(f"  {label} ERROR: red loop was held but red01's ip is not in state — "
                  "start it yourself: sudo systemctl start tlaloc.service on red01")
            return 1
        return 0
    try:
        key = str(ssh_key_path())
        if tlaloc_ops.unit_active(key, red_ip):
            if armed:
                print(f"  {label}: tlaloc loop already active on red01 ({red_ip}) — "
                      "nothing to release")
            state["red_loop_held"] = False
            state.pop("red_hold_failed", None)
            return 0
    except Exception as e:                                   # noqa: BLE001
        print(f"  {label} ERROR: cannot read tlaloc.service state on red01 ({e})")
        return 1
    if not armed:
        return 0
    try:
        tlaloc_ops.start_director(key, red_ip)
        state["red_loop_held"] = False
        state.pop("red_hold_failed", None)
        print(f"  {label}: tlaloc loop released on red01 ({red_ip}) — red is attacking")
        return 0
    except Exception as e:                                   # noqa: BLE001
        state["red_loop_held"] = True
        state["red_hold_failed"] = f"{label}: releasing tlaloc on {red_ip} failed: {e}"
        print(f"  {label} ERROR: releasing the red loop failed ({e}) — run "
              "`sudo systemctl start tlaloc.service` on red01 before play begins")
        return 1


def start_engine_clock(comp_dir, engine_ip=None):
    return cmd_start(SimpleNamespace(engine_ip=engine_ip, scoring_password=None), comp_dir)


def _persist_state(comp_dir, state):
    if hasattr(estate_state, "write_flat"):
        estate_state.write_flat(comp_dir, state)
        return
    document = estate_state.EstateState.load(comp_dir)
    document.absorb(state)
    document.save()


def _pause_all_vms(comp_dir):
    import providers

    document = estate_state.EstateState.load(comp_dir)
    identity = document.data.get("identity") or {}
    # A workspace which never reached a deploy has no ownership scope to pause.
    if not identity.get("run_id") and not document.resources():
        return []
    platform = providers.platform_from_state(comp_dir)
    providers.require_identity(platform)
    return providers.resolve(platform).pause_estate(document)


def _pause_red(comp_dir, state, label="FREEZE"):
    red_ip = (state.get("red") or {}).get("red_ip")
    if not red_ip:
        if state.get("red_deployed"):
            state["red_hold_failed"] = f"{label}: red was deployed but red01's ip is not in state"
            print(f"  {label} ERROR: red was deployed but red01's ip is not in state — cannot "
                  "prove red stopped")
            return 1
        state.pop("red_hold_failed", None)
        return 0
    from estate.config import ssh_key_path
    from red import c3rberus_ops, tlaloc_ops
    key = str(ssh_key_path())
    rc = 0
    try:
        tlaloc_ops.hold_unit(key, red_ip)
        state["red_loop_held"] = True
        state.pop("red_hold_failed", None)
        print(f"  {label}: tlaloc.service stopped and disabled on red01 ({red_ip})")
    except Exception as e:                                   # noqa: BLE001
        state["red_loop_held"] = False
        state["red_hold_failed"] = f"{label}: holding tlaloc on {red_ip} failed: {e}"
        print(f"  {label} ERROR: could not stop tlaloc.service on {red_ip}: {e}")
        rc = 1
    if c3rberus_ops.selected(comp_dir):
        try:
            c3rberus_ops.end(comp_dir, ssh_key=key, red_ip=red_ip)
            print(f"  {label}: c3rberus stopped on red01 ({red_ip})")
        except Exception as e:                               # noqa: BLE001
            state.setdefault("red_hold_failed",
                             f"{label}: stopping c3rberus on {red_ip} failed: {e}")
            print(f"  {label} ERROR: could not stop c3rberus on {red_ip}: {e}")
            rc = 1
    return rc


def _start_c3rberus(comp_dir, state, label="START"):
    from red import c3rberus_ops
    if not c3rberus_ops.selected(comp_dir):
        return 0
    red_ip = (state.get("red") or {}).get("red_ip")
    if not red_ip:
        return 0
    from estate.config import ssh_key_path
    try:
        c3rberus_ops.begin(comp_dir, ssh_key=str(ssh_key_path()), red_ip=red_ip)
        return 0
    except Exception as e:                                   # noqa: BLE001
        print(f"  {label} WARNING: starting c3rberus failed ({e})")
        return 1


def cmd_start(args, comp_dir):
    # Hold the state lock for the entire read-modify-write cycle so a concurrent
    # cmd_end cannot load the same pre-start state and overwrite our flags on persist.
    with _state_lock(Path(comp_dir)):
        return _cmd_start_locked(args, comp_dir)


def _cmd_start_locked(args, comp_dir):
    state = load_state(comp_dir)
    base_url = engine_base(args, comp_dir)
    password = scoring_password(args, state, comp_dir)
    session = login(base_url, password)
    try:
        return _cmd_start_body(args, comp_dir, state, base_url, password, session)
    finally:
        close = getattr(session, "close", None)
        if close:
            close()


def _cmd_start_body(args, comp_dir, state, base_url, password, session):
    eng = engine_status(session, base_url)
    rc = 0

    if state.get("red_staged") and not state.get("red_deployed"):
        from estate.config import ssh_key_path
        from red import tlaloc_ops
        print("  START: deploying the staged implants onto the range...")
        summary = tlaloc_ops.deploy_implants(comp_dir, state,
                                             ssh_key=str(ssh_key_path()))
        if summary:
            state["red_deployed"] = True
            state.pop("red_staged", None)
            _persist_state(comp_dir, state)
            print(f"  START: implants deployed on {summary['red_ip']} — red is in the range")

    if eng.get("competition_started"):
        print("  Competition clock already started.")
        if not state.get("t0"):
            state["t0"] = utc_now_rfc3339()
            _persist_state(comp_dir, state)
    else:
        # T0 is the inject anchor; persist it before the clock POST so a crash right after the POST re-runs start against the same T0 instead of sliding every inject window.
        state["t0"] = utc_now_rfc3339()
        _persist_state(comp_dir, state)
        r = session.post(f"{base_url}/api/competition/start", json={"started": True}, timeout=10)
        r.raise_for_status()
        print(f"  START: competition/start={r.status_code} (the clock is running)")

    if eng.get("running"):
        print("  Engine already scoring.")
    else:
        r = session.post(f"{base_url}/api/engine/pause", json={"pause": False}, timeout=10)
        if r.status_code >= 400 and engine_status(session, base_url).get("running"):
            print("  Engine unpaused concurrently — treating as done.")
        else:
            r.raise_for_status()
            print(f"  START: engine unpause={r.status_code} (rounds are scoring)")

    injects = load_injects(comp_dir)
    if injects:
        want = injects_fingerprint(injects)
        if state.get("injects_created") and state.get("injects_fingerprint") == want:
            print("  Injects already created (fingerprint match) — skipping.")
        else:
            print(f"  Creating {len(injects)} inject(s), windows anchored at T0="
                  f"{state.get('t0') or 'now'}...")
            resolve_inject_times_at(injects, state.get("t0"))
            _created, failed = create_injects(base_url, password, injects,
                                              username="scoring")
            if failed:
                print(f"  WARNING: {len(failed)} inject(s) failed to create: "
                      f"{', '.join(failed)} — re-run start to retry (existing injects are deduped)")
                rc = 1
            else:
                state["injects_created"] = True
                state["injects_fingerprint"] = want

    held_red_rc = release_held_red(state)
    c3_rc = _start_c3rberus(comp_dir, state, label="START")
    rc = rc or held_red_rc or c3_rc

    state["started"] = True
    state["engine_unpaused"] = True
    _persist_state(comp_dir, state)
    print(f"  Competition live at {base_url} — admin pages: /admin, /announcements, /injects")
    return rc


def _apply_engine_pause(session, base_url, pause):
    r = session.post(f"{base_url}/api/engine/pause", json={"pause": pause}, timeout=10)
    if r.status_code >= 400:
        running = bool(engine_status(session, base_url).get("running"))
        if running != (not pause):
            r.raise_for_status()
        print(f"  Engine already {'frozen' if pause else 'scoring'} — syncing red state.")
    else:
        print(f"  {'FREEZE' if pause else 'RESUME'}: engine/pause={r.status_code} — "
              f"rounds {'frozen' if pause else 'scoring again'}")


def cmd_freeze(args, comp_dir, pause):
    with _state_lock(Path(comp_dir)):
        return _cmd_freeze_locked(args, comp_dir, pause)


def _cmd_freeze_locked(args, comp_dir, pause):
    state = load_state(comp_dir)
    if not pause and (state.get("ended") or state.get("ending")):
        print("  ERROR: this event is recorded as ended — resume would re-arm scoring and red "
              "on a finished event. Refusing; deploy a new range for a new event.")
        return 1
    base_url = engine_base(args, comp_dir)
    session = login(base_url, scoring_password(args, state, comp_dir))
    if pause:
        # Red first, then the engine: a crash window must never leave red attacking a range that scores nothing, and a failed hold aborts the freeze instead of freezing blind.
        recorded = estate_state.state_path(comp_dir).exists()
        red_rc = _pause_red(comp_dir, state, label="FREEZE")
        if recorded:
            _persist_state(comp_dir, state)
        if red_rc:
            print("  ERROR: freeze aborted — red could not be held, so the engine was left "
                  "scoring (not frozen). Re-run freeze to retry the hold.")
            return 1
        _apply_engine_pause(session, base_url, True)
        state["engine_unpaused"] = False
        if recorded:
            _persist_state(comp_dir, state)
        return 0
    _apply_engine_pause(session, base_url, False)
    rc = 0
    if state.get("red_deployed") or (state.get("red") or {}).get("red_ip"):
        rc = release_held_red(state, label="RESUME")
        if rc == 0:
            rc = _start_c3rberus(comp_dir, state, label="RESUME")
    state["engine_unpaused"] = True
    if (estate_state.state_path(comp_dir)).exists():
        _persist_state(comp_dir, state)
    return rc


def _finish_end(comp_dir, state):
    try:
        _pause_all_vms(comp_dir)
    except (Exception, SystemExit) as e:                     # noqa: BLE001
        # `ending` lets a re-run finish without logging in to an already-suspended VM; `ended` stays unproven until every owned VM is paused.
        state["ending"] = True
        state.pop("ended", None)
        state["engine_unpaused"] = False
        _persist_state(comp_dir, state)
        print(f"  ERROR: could not pause every team box ({e}) — re-run end to retry.")
        return 1
    state["ended"] = True
    state["engine_unpaused"] = False
    state.pop("ending", None)
    _persist_state(comp_dir, state)
    print("  The competition is over — scoring, red services, and the team boxes are paused.")
    return 0


def cmd_end(args, comp_dir):
    # Same state-lock discipline as cmd_start: the read-modify-write cycle must be
    # serialized against concurrent lifecycle operations.
    with _state_lock(Path(comp_dir)):
        return _cmd_end_locked(args, comp_dir)


def _cmd_end_locked(args, comp_dir):
    state = load_state(comp_dir)
    if state.get("ending") or state.get("ended"):
        return _finish_end(comp_dir, state)
    base_url = engine_base(args, comp_dir)
    session = login(base_url, scoring_password(args, state, comp_dir))
    try:
        already_paused = engine_status(session, base_url).get("running") is False
    except requests.RequestException:
        already_paused = False
    red_rc = _pause_red(comp_dir, state, label="END")
    _persist_state(comp_dir, state)
    if red_rc:
        print("  ERROR: end aborted — red could not be held, so the engine was left scoring "
              "and `ended` was not recorded. Re-run end to retry the hold.")
        return 1
    rc = end_event(base_url, session, comp_dir)
    if rc != 0:
        if not already_paused:
            print("  ERROR: end failed (see above) — the clock may still be scoring and the "
                  "scoreboard capture may be incomplete; `ended` NOT recorded. Re-run end.")
            return 1
        print("  END: the engine was already paused — treating this re-run as the repair.")
    # The VM pause is a separate retryable step: once the engine itself is suspended, a re-run must not need its API to finish pausing the range.
    state["ending"] = True
    state["engine_unpaused"] = False
    _persist_state(comp_dir, state)
    return _finish_end(comp_dir, state)


def cmd_status(args, comp_dir):
    state = load_state(comp_dir)
    base_url = engine_base(args, comp_dir)
    out = {"base_url": base_url,
           "hold_start": bool(state.get("hold_start")),
           "seeded": bool(state.get("seeded")),
           "ended": bool(state.get("ended")),
           "reachable": False}
    try:
        session = login(base_url, scoring_password(args, state, comp_dir))
        out.update(engine_status(session, base_url))
        out["reachable"] = True
    except SystemExit as e:
        out["error"] = str(e)
        print(json.dumps(out, indent=2))
        return 1
    except requests.RequestException as e:
        out["error"] = f"{type(e).__name__}: {e}"
        print(json.dumps(out, indent=2))
        return 1
    print(json.dumps(out, indent=2))
    return 0


