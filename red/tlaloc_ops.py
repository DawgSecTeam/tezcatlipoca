"""tlaloc as the range's red team — facade re-exporting config, plant, and evidence modules."""

import io
import json
import os
import secrets
import shlex
import subprocess
import tarfile
from pathlib import Path

from common.constants import SSH_KEEPALIVE, red_bridge_name
from common.utils import competition_name, local_python
from red.tlaloc_config import (
    CONFIG_KEYS, CONFIG_PATH, DEFAULT_RED_DISK_GB, INSTALL_DIR, INTEL_DIR,
    RED_USER, REPO, STATE_DIR, TAKEDOWN_MODES, TLALOC_REPO, UNIT, UNIT_SRC,
    _coerce, _default_runner, _set_dotted, compfile_lines, compfile_value,
    contract_fields, red_block, red_disk_gb, tlaloc_config, validate_red_block,
    write_config,
)
from red.tlaloc_evidence import (
    VERDICT_FILES, _now, _seeded_boxes, collect_evidence, pull_evidence,
    pull_manifest, red_verdict, status, write_verdict,
)

def ssh_argv(ssh_key, red_ip, remote, timeout=30):
    return ["ssh", "-i", str(ssh_key), "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", *SSH_KEEPALIVE,
            "-o", f"ConnectTimeout={timeout}", f"{RED_USER}@{red_ip}", remote]


def stage_command(comp_dir):
    comp_dir = Path(comp_dir).resolve()
    return (
        f"sudo -n mkdir -p {INSTALL_DIR} {INTEL_DIR} {STATE_DIR} && "
        f"sudo -n chown -R {RED_USER}: {STATE_DIR} {INTEL_DIR} && "
        f"sudo -n tar -xzf - -C {INSTALL_DIR}")


def seed_command():
    """cd and --comp are load-bearing: the package is staged, and blind intel still exits 0."""
    # Source c2.env when it exists — the Mythic operator password arrives that way;
    # Sliver's operator profile is a file the config names, so no env is needed.
    return (f"cd {INSTALL_DIR} && sudo -n bash -c 'set -a; "
            f"[ -f /etc/tlaloc/c2.env ] && . /etc/tlaloc/c2.env; "
            f"set +a; python3 -m tlaloc --config {CONFIG_PATH} --comp {INTEL_DIR} seed'")


def comp_prep_remote_command(transports="all"):
    """Runs ON red01, where the operator profile and the target intel live."""
    return (f"sudo -n rm -rf /root/.sliver/slivers && cd {INSTALL_DIR} && "
            f"sudo -n python3 -m tlaloc --config {CONFIG_PATH} "
            f"--comp {INTEL_DIR} c2-prep --transports {shlex.quote(str(transports))}")


def listeners_command():
    """The same listener bring-up c2-prep does, with no build behind it.

    `comp_prep_remote_command` is not reusable here: it wipes /root/.sliver/slivers, and an
    arm that wiped the matrix mid-event would destroy the very payloads it is about to plant.
    """
    return (f"cd {INSTALL_DIR} && sudo -n python3 -m tlaloc --config {CONFIG_PATH} "
            f"--comp {INTEL_DIR} c2-prep --listeners-only")


def bring_up_listeners(ssh_key, red_ip, *, runner=None):
    """Every transport listener must be live on red01's main daemon before a callback is due.

    A prepared reset reboots red01, and a Sliver server restores its persisted listeners when
    the daemon starts — so a reused matrix says nothing about whether anything is listening.
    """
    proc = _ssh_run(ssh_key, red_ip, listeners_command(), runner=runner, timeout=600)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(
            f"the C2 listeners could not be brought up on red01 ({_tail(proc, 900)}) — no "
            f"implant can check in. A range prepared by older code fails exactly here: "
            f"prepare it again with a deploy.")
    return proc


def _callback_octet(platform):
    """The engine's octet on a box's subnet: gcp's .1 is the VPC gateway, so the engine is .2
    (the same offset common.targets.box_ip applies to the box band)."""
    import providers
    return str(providers.resolve(platform or providers.PROXMOX).gateway_octet())


def _matrix_probe(gateway_octet):
    """Remote check that the frozen payload matrix is complete and dials this run's engine."""
    return ("import json,os; d=json.load(open('manifest.json')); "
            "assert d.get('boxes'); "
            "assert all(os.path.isfile(e['file']) for e in d['boxes'].values()); "
            f"o='{gateway_octet}'; "
            # Match full IP rather than `.<o>:` suffix because dns uses `?resolvers=192.168.<id>.<o>`.
            "assert all(('192.168.' + e['box'].split('-')[-1] + '.' + o) in e['callback'] "
            "for e in d['boxes'].values() "
            "if e['callback'].split('://')[0] in ('mtls','http','https','wg','dns'))")


def payloads_ready(ssh_key, red_ip, *, runner=None, gateway_octet="1"):
    """True if red01 already has a complete frozen payload matrix targeting `gateway_octet`."""
    remote = (f"cd {INTEL_DIR}/red/payloads 2>/dev/null && sudo -n python3 -c "
              f"\"{_matrix_probe(gateway_octet)}\"")
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=120)
    return getattr(proc, "returncode", 1) == 0


def pull_payload_manifest(ssh_key, red_ip, comp_dir, *, runner=None):
    dest = Path(comp_dir) / "red" / "payloads"
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "manifest.json"
    proc = _ssh_run(ssh_key, red_ip, f"sudo -n cat {INTEL_DIR}/red/payloads/manifest.json",
                    runner=runner, timeout=120)
    if getattr(proc, "returncode", 1) != 0 or not getattr(proc, "stdout", ""):
        raise RuntimeError(f"c2-prep wrote no payload manifest on red01 "
                           f"({_tail(proc)})")
    target.write_text(proc.stdout)
    try:
        boxes = (json.loads(proc.stdout) or {}).get("boxes") or {}
    except ValueError as exc:
        raise RuntimeError(f"c2-prep's manifest on red01 is not JSON: {exc}") from exc
    if not boxes:
        raise RuntimeError("c2-prep's manifest lists no payloads — the seed would "
                           "plant nothing")
    return {"path": str(target), "payloads": len(boxes)}


def plant_command():
    return (f"cd {INSTALL_DIR} && sudo -n python3 -m tlaloc "
            f"--config {CONFIG_PATH} --comp {INTEL_DIR} run")


def report_command():
    return (f"cd {INSTALL_DIR} && sudo -n python3 -m tlaloc "
            f"--config {CONFIG_PATH} --comp {INTEL_DIR} report")


def unit_install_command(local_unit=None):
    unit = Path(local_unit) if local_unit else UNIT_SRC
    return (f"sudo -n tee /etc/systemd/system/{UNIT} < {INSTALL_DIR}/systemd/"
            f"{unit.name} >/dev/null && sudo -n systemctl daemon-reload && "
            f"sudo -n systemctl enable --now {UNIT}")


def _env_pairs(body):
    pairs = {}
    for line in (body or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pairs[key.strip()] = value
    return pairs


def comp_prep_command(comp_dir, transports=("http", "webhook")):
    comp_dir = Path(comp_dir).resolve()
    # --state-dir: c2-prep runs on the operator, where the config's VM path is unwritable.
    return [local_python(), "-m", "tlaloc", "--comp", str(comp_dir),
            "--config", str(comp_dir / ".tlaloc-config.yaml"),
            "--state-dir", str(comp_dir / ".tlaloc-state"), "c2-prep",
            "--transports", ",".join(transports)]


def unit_stop_command():
    return f"sudo -n systemctl disable --now {UNIT} || true"


def _ssh_run(ssh_key, red_ip, remote, *, runner=None, timeout=900, input=None):
    runner = runner or _default_runner
    kwargs = {"timeout": timeout}
    if input is not None:
        kwargs["input"] = input
    try:
        return runner(ssh_argv(ssh_key, red_ip, remote), **kwargs)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([], 124, "", f"timeout after {timeout}s")


def _tail(proc, n=300):
    return (((getattr(proc, "stderr", "") or "") + (getattr(proc, "stdout", "") or ""))[-n:])


def require_frozen_payloads(comp_dir):
    payloads = Path(comp_dir) / "red" / "payloads"
    manifest_path = payloads / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"C2 is enabled but comp-prep left no readable frozen payload manifest "
            f"at {manifest_path} — run comp-prep (`tlaloc c2-prep`) before the deploy"
        ) from exc
    boxes = (manifest.get("boxes") if isinstance(manifest, dict) else None) or {}
    if not boxes:
        raise RuntimeError(
            f"comp-prep's manifest at {manifest_path} lists no boxes — the seed would "
            f"plant nothing; re-run comp-prep (`tlaloc c2-prep`)")
    missing = sorted(str(entry.get("file")) for entry in boxes.values()
                     if not (payloads / str(entry.get("file") or "")).is_file())
    if missing:
        raise RuntimeError(
            f"comp-prep's manifest references missing payload file(s) "
            f"{', '.join(missing)} under {payloads} — re-run comp-prep "
            f"(`tlaloc c2-prep`)")


def stage_red01(ssh_key, red_ip, comp_dir, *, runner=None, timeout=600, c2=False):
    comp_dir = Path(comp_dir).resolve()
    if c2:
        require_frozen_payloads(comp_dir)
    if not (TLALOC_REPO / "tlaloc" / "__init__.py").exists():
        raise RuntimeError(f"no tlaloc agent at {TLALOC_REPO}")
    if not UNIT_SRC.exists():
        raise RuntimeError(f"no systemd unit at {UNIT_SRC}")
    tar = subprocess.run(["tar", "-czf", "-", "-C", str(TLALOC_REPO),
                          "tlaloc", "systemd", "config.example.yaml"],
                         capture_output=True)
    if tar.returncode != 0:
        raise RuntimeError("tar of the tlaloc folder failed")
    runner = runner or _default_runner
    remote = (f"sudo -n mkdir -p {INSTALL_DIR} {INTEL_DIR} {STATE_DIR} && "
              f"sudo -n tee /tmp/tlaloc-stage.tgz >/dev/null && "
              f"sudo -n tar -xzf /tmp/tlaloc-stage.tgz -C {INSTALL_DIR} && "
              f"sudo -n rm -f /tmp/tlaloc-stage.tgz")
    # text=False: this pushes a BINARY tar stream on stdin.
    proc = runner(ssh_argv(ssh_key, red_ip, remote),
                  input=tar.stdout, text=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"staging the agent failed: {_tail(proc)}")
    for name in ("teams.json", "boxes.json", "users.json", "box_services.json",
                 "box_vulns.json", "nakon-config.json", ".deploy_state.json",
                 "credentials.txt", "Compfile"):
        source = comp_dir / name
        if not source.exists():
            continue
        # tee creates the file with its default 0644: these carry every team/box password and
        # the engine admin password, and any non-root context on red01 could read them.
        remote_put = (f"sudo -n tee {INTEL_DIR}/{name} >/dev/null && "
                      f"sudo -n chmod 600 {INTEL_DIR}/{name}")
        proc = runner(ssh_argv(ssh_key, red_ip, remote_put),
                      input=source.read_bytes(), text=False, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"pushing {name} failed: {_tail(proc)}")
    # The seed re-reads the Compfile's red_yaml target from the intel dir; unstaged it fails.
    red_yaml = compfile_value(comp_dir, "red_yaml")
    if red_yaml:
        source = comp_dir / red_yaml
        if not source.is_file():
            raise RuntimeError(f"Compfile red_yaml {red_yaml!r} is missing from {comp_dir}")
        staged = shlex.quote(f"{INTEL_DIR}/{red_yaml}")
        proc = runner(ssh_argv(ssh_key, red_ip,
                               f"sudo -n tee {staged} >/dev/null && sudo -n chmod 600 {staged}"),
                      input=source.read_bytes(), text=False, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"pushing {red_yaml} failed: {_tail(proc)}")
    # The planter reads payloads from <intel>/red/payloads/manifest.json; with no local
    # payload a channel cannot plant anything.
    payloads = comp_dir / "red" / "payloads"
    if (payloads / "manifest.json").exists():
        archive = subprocess.run(["tar", "-czf", "-", "-C", str(payloads.parent), "payloads"],
                                 capture_output=True)
        if archive.returncode != 0:
            raise RuntimeError("tar of the frozen payloads failed")
        remote = (f"sudo -n mkdir -p {INTEL_DIR}/red && "
                  f"sudo -n tee /tmp/tlaloc-payloads.tgz >/dev/null && "
                  f"sudo -n tar -xzf /tmp/tlaloc-payloads.tgz -C {INTEL_DIR}/red && "
                  f"sudo -n rm -f /tmp/tlaloc-payloads.tgz")
        proc = runner(ssh_argv(ssh_key, red_ip, remote), input=archive.stdout,
                      text=False, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"staging the frozen payloads failed: {_tail(proc)}")
    return {"ok": True}


def push_config(ssh_key, red_ip, config_text, *, runner=None, timeout=120):
    # tee reads stdin: a 0-byte config still "succeeds" and leaves red01 on tlaloc's defaults.
    remote = (f"sudo -n mkdir -p /etc/tlaloc && "
              f"sudo -n tee {CONFIG_PATH} >/dev/null && sudo -n chmod 600 {CONFIG_PATH}")
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=timeout,
                    input=config_text)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"config push failed: {_tail(proc)}")
    return {"ok": True}


def push_llm_env(ssh_key, red_ip, api_key, *, runner=None, timeout=120):
    """The LLM key rides a separate root-owned env file the agent reads at start."""
    remote = ("sudo -n mkdir -p /etc/tlaloc && "
              "sudo -n tee /etc/tlaloc/env >/dev/null && "
              "sudo -n chmod 600 /etc/tlaloc/env")
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=timeout,
                    input=f"TLALOC_LLM_API_KEY={api_key}\n")
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"pushing the LLM env file failed: {_tail(proc)}")
    return {"ok": True}


def install_unit(ssh_key, red_ip, *, runner=None, timeout=180, enable=True):
    # An enabled-but-stopped unit is not a hold: the next boot starts red on its own. A
    # prepared range carries a snapshot of this disk, so the held state has to be disabled —
    # and stopped: disabling alone leaves a loop that was already running armed.
    if enable:
        remote = (f"sudo -n tee /etc/systemd/system/{UNIT} < {INSTALL_DIR}/systemd/"
                  f"{UNIT_SRC.name} >/dev/null && sudo -n systemctl daemon-reload && "
                  f"sudo -n systemctl enable {UNIT}")
    else:
        remote = (f"if sudo -n tee /etc/systemd/system/{UNIT} < {INSTALL_DIR}/systemd/"
                  f"{UNIT_SRC.name} >/dev/null && sudo -n systemctl daemon-reload && "
                  f"sudo -n systemctl disable {UNIT} && sudo -n systemctl stop {UNIT}; then "
                  f"! sudo -n systemctl is-active --quiet {UNIT}; else exit 1; fi")
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"installing {UNIT} failed: {_tail(proc)}")
    return {"ok": True}


def seed_via_red01(ssh_key, red_ip, *, runner=None, timeout=5400):
    proc = _ssh_run(ssh_key, red_ip, seed_command(), runner=runner, timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"the day-0 seed failed on red01 {red_ip}: {_tail(proc)}")
    return {"ok": True}


def unit_active(ssh_key, red_ip, *, runner=None, timeout=30):
    """Whether the loop is live right now — the state document's flag is not evidence."""
    proc = _ssh_run(ssh_key, red_ip, f"sudo -n systemctl is-active --quiet {UNIT}",
                    runner=runner, timeout=timeout)
    return getattr(proc, "returncode", 1) == 0


def hold_unit(ssh_key, red_ip, *, runner=None, timeout=180):
    """Stop red01's loop, take it out of the boot sequence, and prove the live unit is down.

    A reset's contract is an unarmed range, and it cannot entrust that to whatever enablement
    the restore point happens to carry: an enabled unit answers the reset's own reboot by arming
    the range with no event to belong to.
    """
    remote = (f"sudo -n systemctl stop {UNIT}; sudo -n systemctl disable {UNIT} || exit 1; "
              f"st=$(sudo -n systemctl is-active {UNIT}); "
              f'[ "$st" = inactive ] || [ "$st" = failed ]')
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"holding {UNIT} on {red_ip} failed (still active or not stopped): "
                           f"{_tail(proc)}")
    return {"ok": True}


def start_unit(ssh_key, red_ip, *, runner=None, timeout=60):
    """Open the event: start the loop and let it come back on its own if red01 reboots.

    Enabling here is what pairs with a disabled install — the hold is a disabled unit, so the
    release has to make it live for future boots too, not just for this one.
    """
    remote = (f"sudo -n systemctl enable --now {UNIT} && "
              f"sudo -n systemctl is-active {UNIT}")
    proc = _ssh_run(ssh_key, red_ip, remote, runner=runner, timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"starting {UNIT} on {red_ip} failed: {_tail(proc)}")
    return {"ok": True}


def verify_config_contract(ssh_key, red_ip, *, intended=None, runner=None,
                           timeout=180):
    """Fail when the pushed config dropped a field the deploy meant to set."""
    proc = _ssh_run(ssh_key, red_ip, f"sudo -n cat {CONFIG_PATH}", runner=runner,
                    timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"cannot read {CONFIG_PATH}: {_tail(proc)}")
    import yaml
    pushed = yaml.safe_load(getattr(proc, "stdout", "") or "") or {}
    wanted = _load_intended(intended)
    missing = [f for f in contract_fields(runner=runner)
               if _missing(pushed, f) and not _missing(wanted, f)]
    if missing:
        raise RuntimeError(f"the pushed config dropped {missing} — those features would "
                           f"run on defaults (or be dead) on the VM")
    return {"ok": True}


def _load_intended(intended):
    if intended is None:
        return {}
    if isinstance(intended, dict):
        return intended
    try:
        import yaml
        return yaml.safe_load(Path(intended).read_text()) or {}
    except Exception:
        return {}


def _missing(cfg, dotted):
    node = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return True
        node = node[part]
    return False


def _team_identifiers(team_keys):
    return [team["identifier"] for team in (team_keys or {}).values()
            if team.get("identifier") is not None]


def start_director(ssh_key, red_ip, *, runner=None):
    """Start the red loop — call it AFTER the trail wipe and the tz-ready snapshots.

    Starting it inside `plant_assume_breach` made the agent attack while phase 7 was still
    planting late configs, wiping box logs and snapshotting: the "as delivered" restore
    point then carried live red traffic, and the wipe raced the agent itself.
    """
    return start_unit(ssh_key, red_ip, runner=runner)



def _guest_grow_script():
    # sudo -n throughout: the ssh user is not root. The partition comes from pvs, not from
    # lsblk PKNAME of the root device — that is empty on an LV root.
    return (
        "set -x; ROOT=$(findmnt -no SOURCE /); "
        "PV=$(sudo -n pvs --noheadings -o pv_name 2>/dev/null | head -1 | tr -d ' '); "
        "if [ -n \"$PV\" ] && [ -b \"$PV\" ]; then "
        "  DISK=$(sudo -n lsblk -no PKNAME \"$PV\" 2>/dev/null | head -1); "
        "  NUM=$(cat \"/sys/class/block/$(basename \"$PV\")/partition\" 2>/dev/null); "
        "  if [ -n \"$DISK\" ] && [ -n \"$NUM\" ]; then "
        "    sudo -n growpart \"/dev/$DISK\" \"$NUM\" || true; "
        "  fi; "
        "  sudo -n pvresize \"$PV\" || true; "
        "else "
        "  DISK=$(sudo -n lsblk -no PKNAME \"$ROOT\" 2>/dev/null | head -1); "
        "  NUM=$(cat \"/sys/class/block/$(basename \"$ROOT\")/partition\" 2>/dev/null); "
        "  if [ -n \"$DISK\" ] && [ -n \"$NUM\" ]; then "
        "    sudo -n growpart \"/dev/$DISK\" \"$NUM\" || true; "
        "  fi; "
        "fi; "
        "sudo -n lvextend -l +100%FREE \"$ROOT\" || true; "
        "sudo -n resize2fs \"$ROOT\" || true; df -h /")


def resize_red_disk(comp_dir, red_ip, vmid, *, ssh_key, target_gb=None,
                    runner=None, timeout=600):
    from infra.client import proxmox_api, wait_for_proxmox_task
    import providers
    runner = runner or _default_runner
    target = int(target_gb or red_disk_gb(comp_dir))
    disk = None
    current_gb = None
    if providers.platform_from_state(comp_dir) != providers.PROXMOX:
        # gcp has no qm disk handle and no cluster to look vmid 1160 up in (the
        # proxmox lookup crashed the phase here, live gcp-acc16): red01's boot PD is
        # born at red_disk_gb — the create pins disk_gb — so this is at most a
        # compute disks.resize; the in-guest grow below still runs (idempotent)
        # and its df line is the verdict.
        from estate import config as estate_config, state as estate_state
        from providers.gcp import instance_ops, naming
        from providers.gcp.client import load_credentials
        creds = load_credentials(estate_config.gcp_credentials_path())
        flat = estate_state.load_flat(comp_dir)
        name = naming.instance_name(
            naming.prefix(flat["comp_name"], flat["run_id"]), "tlaloc-red01")
        disk = instance_ops.boot_disk(creds, name)
        current_gb = instance_ops.resize_boot_disk(creds, disk, target)
        # Wait on the SAME channel the grow below dials: wait_for_ssh rides the
        # engine's ControlMaster options, and a first-boot banner stall that outlives
        # one probe's client timeout wedges a 900s-persisted dead master — every
        # retry hit the corpse while the box answered a plain dial seconds later
        # (live twice: gcp-acc19 at the 180s bound, then gcp-acc20 at 300s).
        import time
        deadline = time.time() + 300
        while time.time() < deadline:
            if getattr(_ssh_run(ssh_key, red_ip, "true", runner=runner, timeout=30),
                       "returncode", 1) == 0:
                break
            time.sleep(5)
    else:
        node = None
        for vm in ((proxmox_api("GET", "/cluster/resources", params={"type": "vm"}) or {})
                   .get("data") or []):
            if vm.get("vmid") == vmid:
                node = vm.get("node")
                break
        if not node:
            raise RuntimeError(f"vmid {vmid} not found in the cluster")
        config = (proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config") or {}).get("data") or {}
        disk = next((key for key in ("scsi0", "virtio0", "sata0") if config.get(key)), None)
        if not disk:
            raise RuntimeError(f"vmid {vmid} has no scsi0/virtio0/sata0 disk")
        current_gb = _disk_gb(config.get(disk))
        if not current_gb or current_gb < target:
            # The API wants an absolute size, and the guest grow must wait for PVE's resize task
            # or growpart still sees the old disk.
            res = proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/resize",
                              data={"disk": disk, "size": f"{target}G"})
            upid = (res or {}).get("data") if isinstance(res, dict) else None
            if isinstance(upid, str) and upid.startswith("UPID:"):
                wait_for_proxmox_task(node, upid, timeout=300)
    proc = runner(["ssh", "-i", str(ssh_key), "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=10",
                   f"{RED_USER}@{red_ip}", _guest_grow_script()], timeout=timeout)
    after = None
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        line = line.strip()
        if line.startswith("/dev/") and "%" in line:
            after = _gb_from_df(line)
    ok = after is not None and after >= min(target - 2, target * 0.9)
    return {"ok": bool(ok), "disk": disk, "before_gb": current_gb, "after_gb": after,
            "grew": bool(not current_gb or current_gb < target),
            "detail": _tail(proc, 400)}


def _disk_gb(value):
    import re
    match = re.search(r"size=(\d+(?:\.\d+)?)([GMT])", str(value or ""))
    if not match:
        return None
    number = float(match.group(1))
    return int(number * {"G": 1, "M": 1 / 1024, "T": 1024}[match.group(2)])


def _gb_from_df(line):
    import re
    match = re.search(r"\s(\d+(?:\.\d+)?)([GMT])\s", str(line))
    if not match:
        return None
    number = float(match.group(1))
    return int(number * {"G": 1, "M": 1 / 1024, "T": 1024}[match.group(2)])

from red.tlaloc_plant import (  # noqa: E402
    _replay_account_modes, _seed_and_prove, _wipe_arming_traces,
    deploy_implants, destroy_tlaloc_red, install_red_rules, plant_assume_breach,
)
