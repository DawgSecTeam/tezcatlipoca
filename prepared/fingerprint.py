import json
import re
import time
from pathlib import Path

from config.config_ops import write_state
from infra.client import proxmox_api
from infra.guest_exec import guest_agent_exec_root, guest_agent_exec_windows
from infra.lifecycle import list_snapshots
from red.red01_ops import DNAT_CHAIN, FORWARD_CHAIN, SNAT_CHAIN

REFERENCE = ".prepared-fingerprint.json"
# Bumped when a probe learns new fields: an older reference is re-recorded, not compared (instrument growth is not a range that moved).
PROBE = 2

# `qm` GETs mix live view into config; only the definition survives a rollback. `vmgenid` is regenerated at every start by design — both dropped.
_VOLATILE_VM_KEYS = ("digest", "status", "lock", "agent", "uptime", "template", "id", "name",
                     "vmgenid")

_BOX_LINUX = "ss -H -ltn | awk '{print $4}' | sed 's/.*://' | sort -n -u"
_BOX_WINDOWS = ("(Get-NetTCPConnection -State Listen | ForEach-Object LocalPort "
                "| Sort-Object -Unique)")
# Each chain lives in ONE table and `iptables -S` defaults to filter: asking for the DNAT chain there reads as absent when installed.
_ENGINE_CHAINS = (("filter", FORWARD_CHAIN, "FORWARD"),
                  ("nat", DNAT_CHAIN, "PREROUTING"),
                  ("nat", SNAT_CHAIN, "POSTROUTING"))
_ENGINE_RULES = "; ".join(
    [f"iptables -t {table} -S {chain} 2>/dev/null" for table, chain, _ in _ENGINE_CHAINS]
    + [f"iptables -t {table} -S {parent} 2>/dev/null | grep -F {chain}"
       for table, chain, parent in _ENGINE_CHAINS])
_RED_STATE = ("systemctl list-unit-files --no-legend --no-pager 'tlaloc*' 'sliver*'; "
              "echo '#active'; systemctl is-active tlaloc.service; echo '#daemons'; "
              "pgrep -af sliver-server; echo '#listeners'; sudo -n ss -H -ltunp")


def spec(comp_dir):
    from common.targets import frozen_roster
    from common.windows_ops import is_windows_template
    from estate import config, state
    comp_dir = Path(comp_dir)
    st = state.read_flat(comp_dir) or {}
    node = st.get("node") or ""
    platform = st.get("platform") or "proxmox"
    windows, unmanaged = set(), set()
    boxes_path = comp_dir / "boxes.json"
    if boxes_path.exists():
        for b in json.loads(boxes_path.read_text()):
            if is_windows_template(b.get("template") or ""):
                windows.add(b["name"])
            if b.get("unmanaged") or b.get("in_path"):
                unmanaged.add(b["name"])
    targets = (frozen_roster(comp_dir) or {"targets": {}})["targets"]
    boxes = [(f"{t['team_key']}-{t['box_name']}", t["vmid"], t.get("node") or node, t["ip"],
              t["box_name"] in windows)
             for _k, t in sorted(targets.items())
             if t["box_name"] not in unmanaged]
    red = st.get("red") or {}
    engine_vmid = st.get("scoring_vm_id")
    ports = None
    if red.get("red_ip") or red.get("ip"):
        from red import sliver_ops
        if sliver_ops.sliver_enabled(comp_dir):
            ports = {"daemon_port": str(sliver_ops.DAEMON_PORT),
                     "server": sorted({p["server"] for p in
                                       sliver_ops.transport_ports().values()})}
    out = {
        "platform": platform,
        "comp_dir": str(comp_dir),
        "engine": (engine_vmid, node),
        "boxes": boxes,
        "vms": ([] if platform == "gcp"
                else [(b[0], b[1], b[2]) for b in boxes]
                + [("engine", engine_vmid, node),
                   ("red01", red.get("vmid"), red.get("node") or node)]),
        "red": {"ip": red.get("red_ip") or red.get("ip"), "ports": ports,
                "ssh_key": str(config.ssh_key_path())} if red else None,
    }
    if platform == "gcp":
        from common.utils import load_users_config
        from estate.engine_setup import engine_ctx
        box_user = load_users_config(comp_dir)[0] if (comp_dir / "users.json").exists() else "ubuntu"
        out["engine_ctx"] = engine_ctx(comp_dir)
        out["box_user"] = box_user
    return out


def record(comp_dir):
    fp = capture(spec(comp_dir))
    _write(comp_dir, fp)
    return fp


def check(comp_dir):
    path = Path(comp_dir) / REFERENCE
    s = spec(comp_dir)
    if not path.exists():
        # No reference means the restore cannot be attested; re-baselining here made a reset print "restored" with zero evidence — refuse.
        return ["reference: no prepared-point reference exists for this range, so the rollback "
                "cannot be verified — re-run the deploy that takes the prepared snapshot "
                "(it records the reference) or rebuild this range"]
    ref = json.loads(path.read_text())
    _settle(s, ref)
    now = capture(s)
    if ref.get("probe") != PROBE:
        # A probe bump re-records the engine-rules class: comparing a partial read with a full one reports the instrument's growth as a range that moved.
        diffs = [d for d in compare(ref, now) if not d.startswith("engine.rules")]
        _write(comp_dir, now)
        return [f"note: the engine-rules probe grew (probe {ref.get('probe') or 'none'} → "
                f"{PROBE}) — that class is re-recorded, the rest compared"] + diffs
    diffs = compare(ref, now)
    unseen = _unmeasured(diffs)
    if unseen:
        # Not a delta: the probe never got an answer — an unmeasurable range must not be handed back as restored.
        diffs.append("note: could not be measured (guest agent did not answer after retries): "
                     + ", ".join(unseen) + " — this refusal is a probe failure, retry the reset")
    return diffs


def _unmeasured(diffs):
    return [d.split(":")[0].strip() for d in diffs
            if "'unreachable:" in d or '"unreachable:' in d]


def _settle(s, ref, timeout=180):
    wanted = (ref.get("engine") or {}).get("rules")
    if not wanted:
        return
    deadline = time.time() + timeout
    now = None
    while time.time() < deadline:
        now = _engine(s)
        if now.get("rules") == wanted:
            return now
        time.sleep(10)
    return now


def _write(comp_dir, fp):
    # Atomic like every other state document: an interrupted write must not leave a half file read as truth.
    write_state(Path(comp_dir) / REFERENCE, {**fp, "probe": PROBE})


def capture(s):
    return {"vms": _vms(s), "boxes": _boxes(s), "engine": _engine(s), "red01": _red01(s)}


def compare(reference, now):
    return [d[1:] if d.startswith(".") else d for d in _walk(_measured(reference), now, "")]


def _measured(fp):
    out = {k: v for k, v in (fp or {}).items() if k != "probe"}
    for vm in (out.get("vms") or {}).values():
        for key in _VOLATILE_VM_KEYS:
            (vm.get("config") or {}).pop(key, None)
    return out


def _vms(s):
    out = {}
    for name, vmid, node in s["vms"]:
        if not vmid:
            continue
        cfg = proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}
        data = cfg.get("data") or {}
        out[name] = {"config": {k: v for k, v in sorted(data.items())
                               if k not in _VOLATILE_VM_KEYS},
                     "snapshots": sorted(list_snapshots(node, int(vmid)))}
    return out


def _agent_exec(node, vmid, script, windows=False, attempts=5, delay=8):
    run = guest_agent_exec_windows if windows else guest_agent_exec_root
    last = "unreachable:Timeout"
    for attempt in range(max(1, attempts)):
        try:
            _rc, raw, err = run(node, int(vmid), script)
            return (raw or "") + (err or "")
        except Exception as exc:                                # noqa: BLE001 - reported below
            last = "unreachable:" + type(exc).__name__
            if attempt + 1 < attempts:
                time.sleep(delay)
    return last


def _ssh_probe_box(s, ip, windows, attempts=5, delay=8):
    from common.ssh_ops import ssh_via_gateway
    from common.windows_ops import ssh_windows
    ectx = s["engine_ctx"]
    user = s.get("box_user") or "ubuntu"
    last = "unreachable:Timeout"
    for attempt in range(max(1, attempts)):
        try:
            r = (ssh_windows(ectx, ip, _BOX_WINDOWS, user=user, timeout=60) if windows
                 else ssh_via_gateway(ectx, ip, _BOX_LINUX, timeout=60, user=user))
            if r.returncode == 0:
                return (r.stdout or "") + (r.stderr or "")
            last = f"unreachable:rc{r.returncode}"
        except Exception as exc:                                # noqa: BLE001
            last = "unreachable:" + type(exc).__name__
        if attempt + 1 < attempts:
            time.sleep(delay)
    return last


def _boxes(s):
    out = {}
    gcp = s.get("platform") == "gcp"
    for name, vmid, node, ip, windows in s["boxes"]:
        raw = (_ssh_probe_box(s, ip, windows) if gcp
               else _agent_exec(node, vmid, _BOX_WINDOWS if windows else _BOX_LINUX, windows))
        out[name] = raw if raw.startswith("unreachable:") else parse_ports(raw)
    return out


def _engine(s):
    if s.get("platform") == "gcp":
        from common.ssh_ops import ssh_on_gateway
        try:
            r = ssh_on_gateway(s["engine_ctx"], f"sudo bash -c {json.dumps(_ENGINE_RULES)}",
                               timeout=60)
            raw = (r.stdout or "") + (r.stderr or "") if r.returncode == 0 else f"unreachable:rc{r.returncode}"
        except Exception as exc:                                # noqa: BLE001
            raw = "unreachable:" + type(exc).__name__
        return {"rules": raw if raw.startswith("unreachable:") else parse_rules(raw)}
    vmid, node = s["engine"]
    raw = _agent_exec(node, vmid, _ENGINE_RULES)
    return {"rules": raw if raw.startswith("unreachable:") else parse_rules(raw)}


def _red01(s):
    if not s["red"]:
        return {}
    from red import tlaloc_ops                                    # cycle: it imports this tree
    try:
        proc = tlaloc_ops._ssh_run(s["red"]["ssh_key"], s["red"]["ip"], _RED_STATE, timeout=120)
    except Exception as exc:                                      # noqa: BLE001 - reported, like _agent_exec
        return {"unreachable": type(exc).__name__}
    return parse_red_state((proc.stdout or "") + (proc.stderr or ""), s["red"]["ports"])


_EPHEMERAL = 49152  # RFC 6335 dynamic range, dropped: Windows rebinds high ports every boot (box runtime, not range state)


def parse_ports(raw):
    ports = {int(p) for p in re.findall(r"(?m)^\s*(\d{1,5})\s*$", raw)}
    return sorted(p for p in ports if p < _EPHEMERAL)


def parse_rules(raw):
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    seen, ordered = set(), []
    for ln in lines:
        if (ln.startswith(("-A", "-N")) or "RANGE-RED" in ln) and ln not in seen:
            seen.add(ln)
            ordered.append(ln)
    return ordered


def parse_red_state(raw, transport_ports):
    blocks = {}
    current = "units"
    for line in raw.splitlines():
        marker = {"#active": "active", "#daemons": "daemons", "#listeners": "listeners"}\
            .get(line.strip())
        if marker:
            current = marker
            continue
        blocks.setdefault(current, []).append(line)
    units = {}
    for line in blocks.get("units", []):
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(".service"):
            units[parts[0]] = parts[1]          # UNIT FILE STATE PRESET — the middle one moves
    daemons = {}
    for line in blocks.get("daemons", []):
        pid = line.split(" ", 1)[0]
        lport = re.search(r"--lport\s+(\d+)", line)
        if transport_ports and pid.isdigit() and lport:
            daemons[pid] = "main" if lport.group(1) == transport_ports["daemon_port"] \
                else "build:" + lport.group(1)
    listeners = {}
    for line in blocks.get("listeners", []):
        port = re.search(r":(\d+)\s", line)
        pid = re.search(r"pid=(\d+)", line)
        if port and pid:
            listeners.setdefault(port.group(1), daemons.get(pid.group(1), "?"))
    wanted = {str(p) for p in (transport_ports or {}).get("server", [])}
    return {"units": units,
            "armed": any(ln.strip() == "active" for ln in blocks.get("active", [])),
            "listeners": {p: listeners.get(p, "absent") for p in sorted(wanted, key=int)}}


def _walk(before, after, path):
    if isinstance(before, dict) and isinstance(after, dict):
        out = []
        for key in sorted(set(before) | set(after)):
            if key not in before:
                out.append(f"{path}.{key}: absent at snapshot, {after[key]!r} after rollback")
            elif key not in after:
                out.append(f"{path}.{key}: {before[key]!r} at snapshot, absent after rollback")
            else:
                out.extend(_walk(before[key], after[key], f"{path}.{key}"))
        return out
    if before != after:
        return [f"{path}: at-snapshot={before!r} after-rollback={after!r}"]
    return []
