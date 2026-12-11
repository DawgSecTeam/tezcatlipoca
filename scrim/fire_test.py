import json
import shlex
import time
from pathlib import Path

from common.targets import frozen_roster
from estate import config
from scrim import compworld
from scrim import core
from common import procs
from scrim import quotient_api
from scrim.core import log


def _red_restore(args, web_ip, unit, sudo_web01):
    """A reused range's down unit is red's damage, and a plain start cannot undo a
    rename/break mode: apply red's own recipe for it before falling back to start."""
    from scrim import red_link
    run_dir = Path(getattr(args, "run_dir", "") or "")
    if not run_dir.is_dir():
        return False
    world = run_dir / "evidence" / "red" / "world.json"
    if not world.is_file():
        try:
            # A hint, not evidence: bounded, because this runs inside the pre-T0 fire test and
            # the full report grace stalled a fresh deploy for half an hour on a unit red never
            # touched (run-b92d83e5).
            red_link.pull_red_state(args, grace=60)
        except Exception:                       # evidence only; the plain start still runs
            return False
    try:
        data = json.loads(world.read_text())
    except (OSError, ValueError):
        return False
    wanted = unit.removesuffix(".service").lower()
    for entry in data.get("restores") or []:
        if entry.get("ip") != web_ip:
            continue
        if str(entry.get("service") or "").removesuffix(".service").lower() != wanted:
            continue
        recipe = entry.get("recipe") or []
        steps = recipe if isinstance(recipe, list) else [recipe]
        ran = 0
        for step in steps:
            step = str(step).strip()
            if not step or step.startswith("#"):
                continue
            sudo_web01(step)
            ran += 1
        if ran:
            log(f"fire test: applied red's restore recipe for {unit} ({ran} step(s))")
            return True
    return False


def _box_ip(comp, creds, box):
    ip = (frozen_roster(comp) or {}).get("targets", {}).get(f"team1-{box}", {}).get("ip")
    if ip:
        return ip
    try:
        octet = {b["name"]: b.get("last_octet")
                 for b in core.read_comp_json(comp, "boxes.json")}.get(box)
    except (OSError, ValueError):
        octet = None
    return f"192.168.{creds['TEAM1_ID']}.{octet or 4}"


def write_verify_log(args, label, r):
    """Keep the whole verify output — the per-config detail behind a FAIL is what the console tail drops."""
    run_dir = getattr(args, "run_dir", None)
    if not run_dir:
        return None
    path = Path(run_dir) / "verify.log"
    with path.open("a") as fh:
        fh.write(f"\n===== verify [{label}] rc={r.returncode} {core.now_iso()} =====\n")
        fh.write((r.stdout or "") + "\n=== STDERR ===\n" + (r.stderr or ""))
    core.secure_evidence(path)
    test_dir = getattr(args, "test_dir", None)
    if test_dir:
        from artifacts_lib import artifacts_ops
        artifacts_ops.update_manifest(test_dir, verify={
            "exit_code": r.returncode, "interim": "interim" in label,
            "log": "evidence/harness/verify.log"})
    return path


# this verify runs BEFORE red/blue staging, so gates registered during it (pins_registered)
# read interim; the pre-T0 verify after staging is the authoritative one
def stage_verify(args, comp, creds, label="interim (pre-staging)"):
    log(f"verify-competition + fire test [{label}]")
    r = procs.run(compworld.verify_cmd(comp, creds, "--interim"),
                  cwd=core.REPO, env=compworld.verify_env(creds), timeout=1800, check=False)
    print("\n".join((r.stdout or "").splitlines()[-25:]))
    write_verify_log(args, label, r)
    if r.returncode != 0:
        log(f"WARNING: verify reported failures (continuing — investigate before event; "
            f"result is {label}"
            + (" — the pre-T0 verify after staging is the authoritative one" if "interim" in label
               else "") + ")")
    base = core.box_ssh_base(creds)

    def ssh_box(box, cmd, timeout=60):
        return procs.run_tree(base + [f"{creds['BOX_USER']}@{_box_ip(comp, creds, box)}", cmd],
                              timeout=timeout, check=False)

    # password via stdin, never argv: ps-readable and quote-breaking (same pattern as the shared SSH helpers)
    def sudo_box(box, script, timeout=120):
        argv, stdin_text = procs.box_sudo_stdin(base,
                                               f"{creds['BOX_USER']}@{_box_ip(comp, creds, box)}",
                                                creds["BOX_PW"], script)
        return procs.run_tree(argv, timeout=timeout, check=False, stdin_text=stdin_text)

    run_fire_test(args, comp, creds, ssh_box, sudo_box)


# teardown leaves the scoring loop paused and it never self-resumes; a paused loop cannot register the down
def _ensure_round_loop(comp, creds):
    base = f"http://{creds['ENGINE_IP']}"
    try:
        import requests
        from verifier.creds import load_admin_password
        pw = creds.get("ADMIN_PW") or load_admin_password(comp, None)
    except Exception as e:                                   # noqa: BLE001
        log(f"fire test: cannot resolve the admin session ({e}) — round loop unchecked")
        return
    try:
        s = requests.Session()
        r = s.post(f"{base}/api/login", json={"username": "admin", "password": pw},
                   timeout=10)
        if r.status_code != 200:
            log(f"fire test: admin login HTTP {r.status_code} — round loop unchecked")
            return
        eng = s.get(f"{base}/api/engine", timeout=10).json()
    except Exception as e:                                   # noqa: BLE001
        log(f"fire test: /api/engine unreadable ({e}) — round loop unchecked")
        return
    if not isinstance(eng, dict) or eng.get("running") is not False:
        return
    try:
        r2 = s.post(f"{base}/api/engine/pause", json={"pause": False}, timeout=10)
        log(f"fire test: scoring loop was PAUSED (left by the previous teardown) — "
            f"unpaused (HTTP {r2.status_code}); the scoreboard advances again")
    except Exception as e:                                   # noqa: BLE001
        log(f"fire test: unpause failed ({e}) — the fire test will likely fail")


# raises rather than warns: firing blue into an unproven scoring path costs the whole event
def run_fire_test(args, comp, creds, ssh_box, sudo_box):

    _ensure_round_loop(comp, creds)
    cands = compworld.fire_candidates(comp)
    if not cands:
        raise RuntimeError(
            "fire test: no scored service in this comp can be stopped from the harness — every "
            "box_services pin is a service with no systemd unit (a Windows-only scored set), so "
            "the scoring path cannot be proven. Fire one by hand (stop the service on team1, "
            "watch its row go DOWN, start it, watch it come UP) before running the event.")
    # A pin's name proves nothing about the box: a candidate is only fired when its unit is
    # actually installed there (splunk01 carries no Splunkd unit, and stopping a unit that does
    # not exist can never be restored).
    def probe_for(units):
        return ('u=""; for c in %s; do systemctl list-unit-files "$c.service" --no-legend '
                '2>/dev/null | grep -q . && u=$c && break; done; echo "$u"' % " ".join(units))

    cand, unit, tried = None, None, []
    for c in cands:
        r = ssh_box(c["box"], probe_for(c["units"]))
        found = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""
        tried.append(f"{c['box']} ({'/'.join(c['units'])})")
        if found:
            cand, unit = c, found
            break
    if cand is None:
        raise RuntimeError(
            "fire test: no scored service in this comp is installed on its box — probed "
            + "; ".join(tried)
            + ". Fire one by hand (stop the service on team1, watch its row go DOWN, start it, "
            "watch it come UP) before running the event.")

    box, svc_port, svc_display = cand["box"], cand["port"], cand["display"]
    web_ip = _box_ip(comp, creds, box)

    def ssh_web01(cmd, timeout=60):
        return ssh_box(box, cmd, timeout=timeout)

    def sudo_web01(script, timeout=120):
        return sudo_box(box, script, timeout=timeout)

    args.web_unit = unit
    log(f"fire test unit: {unit} on {web_ip} (box {box}, port {svc_port})")
    port = config.active().knobs.scrim_web01_port or svc_port

    # an aborted fire test can leave the unit stopped; a stop-then-restore from an already-down service proves nothing
    st = ssh_web01(f"systemctl is-active {shlex.quote(unit)}")
    state = (st.stdout or "").strip().splitlines()[-1] if (st.stdout or "").strip() else "unknown"
    if state != "active":
        log(f"fire test: WARNING {unit} on {web_ip} is '{state}' — a previous aborted run "
            f"left it down; restoring before testing")
        # red's own undo first: a rename/break mode cannot be healed by starting the unit
        _red_restore(args, web_ip, unit, sudo_web01)
        sudo_web01(f"systemctl unmask {shlex.quote(unit)}; "
                   f"systemctl start {shlex.quote(unit)}")
        deadline = time.time() + 180
        while time.time() < deadline:
            time.sleep(15)
            st = ssh_web01(f"systemctl is-active {shlex.quote(unit)}")
            state = ((st.stdout or "").strip().splitlines() or ["unknown"])[-1]
            if state == "active":
                break
        if state != "active":
            raise RuntimeError(
                f"fire test: {unit} on {web_ip} was already down (pre-existing outage) and "
                f"could not be restored. Fix it by hand first — ./mybox {box} 'echo $BOX_PW | "
                f"sudo -S systemctl unmask {unit} && sudo systemctl start {unit}' — or "
                f"redeploy-competition.py --boxes {box} --mode rollback-ready.")
        log(f"fire test: pre-existing outage on {unit} restored — proceeding")

    def web01_http():
        r = procs.run_tree(["ssh", "-i", creds["KEY_PATH"], *core.SSH_NOCHECK,
                            f"{creds['VM_USER']}@{creds['ENGINE_IP']}",
                            f"curl -sm 10 -o /dev/null -w '%{{http_code}}' "
                            f"http://{web_ip}:{port}/"],
                           timeout=45, check=False)
        return (r.stdout or "").strip()

    # watch only the fired service's row: other scored services may legitimately start down
    def scoreboard_down():
        try:
            rows = quotient_api.parsed_status(creds, "team1")
            wanted = f"{box}-{svc_display}"
            fired = next((s for s in rows if s["service"] == wanted), None)
            if fired is None:
                fired = next((s for s in rows if s["service"].startswith(f"{box}-")), None)
            if fired is None:
                fired = rows[0]
            return not fired["up"], None
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"

    sudo_web01(f"systemctl stop {shlex.quote(unit)}")
    # the scoreboard lags a round or two: poll until the fast engine-path probe and it agree
    down = down_err = None
    http_down = ""
    deadline = time.time() + 360
    while time.time() < deadline:
        time.sleep(30)
        down, down_err = scoreboard_down()
        http_down = web01_http()
        if down is True and http_down in ("", "000"):
            break
    log(f"fire test: after stop — scoreboard down={down}"
        + (f" ({down_err})" if down_err else "")
        + f", web01 http={http_down or 'no answer'}")

    restored = healed = False
    for attempt in (1, 2, 3):
        # unmask first: a masked unit makes start a silent no-op
        sudo_web01(f"systemctl unmask {shlex.quote(unit)}; "
                   f"systemctl start {shlex.quote(unit)}")
        up = up_err = None
        http_up = ""
        deadline = time.time() + (240 if attempt == 1 else 120)
        while time.time() < deadline:
            time.sleep(30)
            up, up_err = scoreboard_down()
            http_up = web01_http()
            if up is False and http_up not in ("", "000"):
                break
        restored = up is False
        healed = restored and http_up not in ("", "000")
        log(f"fire test: restore attempt {attempt} — scoreboard "
            f"{'up' if up is False else ('unreadable' if up is None else 'still down')}"
            f"{f' ({up_err})' if up_err else ''}, web01 http={http_up or 'no answer'}")
        if healed:
            break
    log(f"fire test: down_detected={down} restored={restored} healed={healed}")
    if not (down and restored and healed):
        raise RuntimeError(
            f"fire test failed — team1 {box}-{svc_display} was not verifiably down and "
            f"restored, so the scoring path is unproven. Manual fix: ./mybox {box} 'echo $BOX_PW"
            f" | sudo -S systemctl unmask {unit} && sudo systemctl start {unit}', confirm "
            f"http://{web_ip}:{port}/ answers from the engine, then re-run "
            "(the fire test re-validates before T0).")
