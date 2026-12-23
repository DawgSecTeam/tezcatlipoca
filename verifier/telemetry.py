"""Pre-T0 proof that declared feeds are indexing; expectations live in competitions/<comp>/telemetry.json (credentials must be team-known packet-grade values)."""

import json
import shlex
import time
from pathlib import Path

from verifier import context
from verifier.model import CheckError, bool_gate, gate_skip


def load_expectations(comp_dir):
    p = Path(comp_dir) / "telemetry.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except ValueError as e:
        raise CheckError(f"telemetry.json unreadable: {e}")
    return data.get("expected") or []


# the curl one-liner executed ON the team's box (as the box user — splunk REST is the door; the filesystem under /opt/splunk is root-owned by design)
def probe_cmd(e):
    argv = ["curl", "-sk", "-m", "25",
            "-u", f"{e.get('auth_user', 'admin')}:{e.get('auth_password', '')}"]
    for key, value in (e.get("params") or {}).items():
        argv += ["--data-urlencode", f"{key}={value}"]
    argv.append(e["url"])
    return " ".join(shlex.quote(a) for a in argv)


def _count_in(body, field):
    data = json.loads(body)
    results = data.get("results") or []
    if not results:
        return 0
    return int(float(results[0].get(field, 0)))


RETRIES = 1
RETRY_WAIT_S = 90  # slow-ingest grace: a forwarder mid-flush needs a beat to land events


def _probe_once(ctx, ip, e):
    try:
        proc = context.ssh_via_gateway(ctx, ip, probe_cmd(e), timeout=45)
    except CheckError as e2:
        return False, str(e2)
    try:
        count = _count_in(proc.stdout or "", e.get("count_field", "n"))
    except (ValueError, KeyError) as e2:
        return False, f"probe answer unreadable: {e2}"
    return count >= int(e.get("min_count", 1)), f"count={count}"


def check_telemetry(ctx, comp_dir, teams, boxes):
    expected = load_expectations(comp_dir)
    if not expected:
        return gate_skip("telemetry", "no telemetry.json — the comp declares no ingest "
                         "expectations", gating=False)
    # boxes arrives as the GENERATED machine list (names like splunk01-team134 with a concrete ip), not boxes.json; map (box, team-ident) -> machine ip, with {name, last_octet} fixtures falling back to octets.
    ip_by_boxteam = {}
    for b in boxes:
        name, ip = b.get("name", ""), b.get("ip", "")
        if "-team" in name and ip:
            base, _, tid = name.rpartition("-team")
            ip_by_boxteam[(base, tid)] = ip
    octet_by_box = {b["name"]: b.get("last_octet") for b in boxes}
    failures, probes = [], 0
    for team_key, tdata in teams.items():
        ident = tdata.get("identifier") if isinstance(tdata, dict) else tdata
        for e in expected:
            octet = octet_by_box.get(e["box"])
            label = f"{team_key}:{e.get('label', e['box'])}"
            ip = ip_by_boxteam.get((e["box"], str(ident))) if ident else None
            if ip is None:
                if not ident or octet is None:
                    failures.append(f"{label} (box/identifier unresolved)")
                    continue
                ip = f"192.168.{ident}.{octet}"
            probes += 1
            for attempt in range(RETRIES + 1):
                ok, note = _probe_once(ctx, ip, e)
                if ok:
                    break
                if attempt < RETRIES:
                    time.sleep(RETRY_WAIT_S)
                else:
                    failures.append(f"{label} ({note})")
    if failures:
        return bool_gate("telemetry", False,
                         f"{len(failures)}/{probes} feeds not fresh — "
                         + "; ".join(failures[:4])[:220])
    return bool_gate("telemetry", True, f"{probes} declared feed(s) fresh across "
                                        f"{len(teams)} team(s)")
