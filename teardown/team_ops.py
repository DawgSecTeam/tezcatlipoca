"""Per-team teardown: remove ONE team from a live range (the mid-event drop-out).

Everything is scoped to the deleted team — the other teams' VMs, the engine and the
templates are never addressed. Resumable by re-running."""

import base64
import json
import os
import time
from pathlib import Path

import requests
import urllib3

from estate import config
from estate import state as estate_state
from infra.ownership import Refusal, parse_vm_tags
from multinode.placement_record import activate_placement, read_placement, record_of
from teardown.machinery import load_ownership, pre_stop_windows_boxes

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _engine_ctx(state):
    from estate import config as estate_config
    cfg = estate_config.active()
    return {"scoring_engine_ip": state.get("engine_mgmt_ip") or "",
            "ssh_key_path": str(estate_config.ssh_key_path()),
            "vm_username": cfg.engine.username}


def _team_prefix(team_key, team):
    # team 1 is named `team1-<box>` (targets.enumerate_targets), every other team `<identifier>-<box>`.
    return team_key if team_key == "team1" else str(team["identifier"])


def _destroy_gcp_team(document, ownership, team_key, team, log):
    from providers.gcp import compute, instance_ops, naming
    creds = compute.session()
    prefix = naming.prefix(ownership.comp, ownership.run_id)
    team_head = f"{prefix}-{_team_prefix(team_key, team)}-"
    problems = []
    for row in list(document.resources("team_box")):
        name = row.get("name") or ""
        if not name.startswith(team_head):
            continue
        info = compute.instance(creds, name)
        if info is None:
            document.forget("team_box", name=name, vmid=row.get("vmid"))
            continue
        if not naming.owned(info, ownership.comp, ownership.run_id):
            problems.append(f"{name}: not owned by this run (labels {info.get('labels')})")
            continue
        instance_ops.delete(creds, name)
        document.forget("team_box", name=name, vmid=row.get("vmid"))
        log(f"  destroyed team_box {name}")
    for info in compute.instances(creds):
        if (info.get("name") or "").startswith(team_head) and naming.owned(
                info, ownership.comp, ownership.run_id):
            instance_ops.delete(creds, info["name"])
            log(f"  swept team_box {info['name']}")
    for disk in compute.disks(creds):
        if ((disk.get("name") or "").startswith(team_head)
                and naming.owned(disk, ownership.comp, ownership.run_id)
                and not disk.get("users")):
            compute.delete_op(creds, disk["selfLink"])
            log(f"  destroyed orphan disk {disk['name']}")
    document.save()
    alive = [i["name"] for i in compute.instances(creds)
             if (i.get("name") or "").startswith(team_head)
             and naming.owned(i, ownership.comp, ownership.run_id)]
    if alive:
        problems.append(f"still in GCE: {', '.join(alive)}")
    for disk in compute.disks(creds):
        if disk["name"].startswith(team_head):
            problems.append(f"disk {disk['name']} still stands")
    return problems
def team_resources(document, team_key, team):
    prefix = _team_prefix(team_key, team) + "-"
    vmids = {row["vmid"] for row in document.resources("team_box")
             if (row["name"] or "").startswith(prefix)}
    wanted = {f"vmbr{team['identifier']}", f"vmbrW{team['identifier']}"}
    bridges = {(row["bridge"] or row["name"]) for row in document.resources("bridge")} & wanted
    return vmids, bridges


def _deactivate_team(base_url, scoring_password, team_key, identifier):
    # Quotient has no team delete: active:false drops it from scoring rounds.
    session = requests.Session()
    r = session.post(f"{base_url}/api/login",
                     json={"username": "scoring", "password": scoring_password}, timeout=10)
    r.raise_for_status()
    r = session.get(f"{base_url}/api/teams", timeout=10)
    r.raise_for_status()
    tid = next((t["ID"] for t in r.json() if t.get("Name") == team_key), None)
    if tid is None:
        return "team not present in Quotient (already removed)"
    r = session.post(f"{base_url}/api/admin/teams", timeout=10,
                     json={"teams": [{"id": tid, "identifier": str(identifier), "active": False}]})
    r.raise_for_status()
    return f"deactivated (Quotient id {tid})"


def _refresh_engine_conf(comp_dir, teams, boxes, state, name, log):
    from engine.engine_event_ops import push_event_conf
    push_event_conf(comp_dir, teams, boxes, _engine_ctx(state), name,
                    inject_password=state.get("inject_password"),
                    admin_password=state.get("admin_password"),
                    scoring_password=state.get("scoring_password"),
                    postgres_password=state.get("postgres_password"),
                    redis_password=state.get("redis_password"),
                    box_creds=state.get("box_creds") or {},
                    box_password=state.get("box_password"),
                    extra_credlists=({"domain": state["domain_creds"]}
                                     if state.get("domain_creds") else None))
    log("  event.conf re-pushed without the team (Quotient restarts — scoreboard blips ~1 min)")


def _refresh_portal_config(comp_dir, team_key, log):
    # The portal reads portal.json once at startup: drop the team and restart the container.
    from engine.engine_cmd_ops import _run_engine_cmd
    config_path = Path(comp_dir) / "portal.json"
    if not config_path.exists():
        return "portal not deployed"
    config = json.loads(config_path.read_text())
    if team_key not in (config.get("teams") or {}):
        return "team not in portal.json"
    config["teams"].pop(team_key)
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    b64 = base64.b64encode(json.dumps(config, indent=2).encode()).decode()
    _run_engine_cmd(_engine_ctx(estate_state.load_flat(comp_dir)),
                    f"echo '{b64}' | base64 -d | sudo tee /opt/tez-portal/portal.json >/dev/null && "
                    f"sudo chmod 600 /opt/tez-portal/portal.json && "
                    f"cd /opt/tez-portal && sudo docker compose restart portal",
                    timeout=180, step="portal config refresh")
    return "portal.json re-pushed without the team"


def run_team_teardown(comp_dir, team_key, *, name=None, env=None, log=print):
    comp_dir = Path(comp_dir)
    env = dict(env if env is not None else os.environ)
    # Activate the placement BEFORE the ownership gate reads the ambient endpoint: a
    # multi-node range's engine host is only in the placement record, so load_ownership
    # against the ambient config refused its own range.
    early_placement = read_placement(comp_dir)
    if early_placement:
        activate_placement(early_placement)
        env.update(config.proxmox_env())
    deployed_state, ownership = load_ownership(comp_dir)

    teams = json.loads((comp_dir / "teams.json").read_text())
    if team_key not in teams:
        raise Refusal(saw=f"teams.json without '{team_key}'",
                      expected="the team key of a deployed team (one of "
                               f"{', '.join(sorted(teams))})",
                      remedy="delete with the exact team key shown on the run page")
    if team_key not in (deployed_state.get("teams") or {}):
        raise Refusal(saw=f"'{team_key}' missing from the state document's teams",
                      expected="a team this deploy owns",
                      remedy="nothing to do — the team was already deleted")
    team = teams[team_key]
    identifier = team["identifier"]
    boxes = json.loads((comp_dir / "boxes.json").read_text())
    if name is None:
        from common.utils import load_compfile
        name = load_compfile(comp_dir / "Compfile")[0]

    is_gcp = (deployed_state.get("platform") or "proxmox") == "gcp"
    document = estate_state.EstateState.load(comp_dir)
    problems = []
    if is_gcp:
        log(f"  Team '{team_key}' (identifier {identifier}, GCP) — ownership run id '{ownership.run_id}'.")
        problems = _destroy_gcp_team(document, ownership, team_key, team, log)
    else:
        placement = read_placement(comp_dir)
        default_node = config.active().proxmox.node
        nodes = [default_node]
        team_nodes = None
        if placement:
            nodes = [record_of(placement, s["name"]).node for s in placement["satellites"]] + [default_node]
            activate_placement(placement)
            # Callers snapshot os.environ BEFORE activate_placement — see run_terminal_teardown.
            env.update(config.proxmox_env())
            if team_key in (placement.get("team_nodes") or {}):
                team_nodes = {team_key: record_of(placement, placement["team_nodes"][team_key]).node}

        vmids, bridges = team_resources(document, team_key, team)
        if not vmids:
            log(f"  Team '{team_key}': no clones left in the recorded inventory — finishing the "
                f"deactivation and refresh only (re-run of an interrupted teardown).")

        log(f"  Team '{team_key}' (identifier {identifier}): {len(vmids)} clone(s), "
            f"{len(bridges)} bridge(s) — ownership run id '{ownership.run_id}'.")

        log("  Hard-stopping the team's clones...")
        pre_stop_windows_boxes({team_key: team}, boxes, default_node,
                               team_nodes=team_nodes, ownership=ownership)

        from estate import destroy as estate_destroy
        _, refused, _, _ = estate_destroy.destroy_tier(document, "team_box", only=vmids, log=log)
        problems += [f"{r['entry']['name']}: {r['reason']}" for r in refused]
        if not problems and bridges:
            _, refused, _, _ = estate_destroy.destroy_tier(document, "bridge", only=bridges, log=log)
            problems += [f"{r['entry']['name']}: {r['reason']}" for r in refused]
        document.save()

        prefix = _team_prefix(team_key, team) + "-"
        for node in ([team_nodes[team_key]] if team_nodes else nodes):
            try:
                from infra.client import proxmox_api
                vms = proxmox_api("GET", f"/nodes/{node}/qemu")["data"]
            except Exception as e:  # noqa: BLE001
                problems.append(f"could not verify on {node}: {e}")
                continue
            # Tag-proof too: team1's VMs are named `team1-<box>` in EVERY competition, so a
            # name match alone reported a concurrent range's box as this one's survivor.
            alive = [v for v in vms if (v.get("name") or "").startswith(prefix)
                     and set(ownership.tags) <= parse_vm_tags(v.get("tags"))]
            if alive:
                problems.append(f"still on {node}: " + ", ".join(
                    f"{v.get('name')} (vmid {v['vmid']})" for v in alive))

    if problems:
        return {"clean": False, "problems": problems}

    log(f"  Deactivating '{team_key}' in Quotient...")
    scoring_ip = _engine_ctx(deployed_state)["scoring_engine_ip"]
    try:
        log(f"    {_deactivate_team(f'http://{scoring_ip}', deployed_state.get('scoring_password'), team_key, identifier)}")
    except Exception as e:  # noqa: BLE001
        problems.append(f"Quotient deactivation failed ({type(e).__name__}: {e}) — the dead "
                        "team's checks keep scoring SLA penalties; re-run to retry")
        return {"clean": False, "problems": problems}

    remaining = {k: v for k, v in teams.items() if k != team_key}
    state = deployed_state
    try:
        _refresh_engine_conf(comp_dir, remaining, boxes, state, name, log)
        log(f"    {_refresh_portal_config(comp_dir, team_key, log)}")
    except Exception as e:  # noqa: BLE001
        problems.append(f"engine/portal refresh failed ({type(e).__name__}: {e}) — the team's "
                        "VMs are destroyed and it is deactivated, but its logins live on; "
                        "re-run to retry")
        return {"clean": False, "problems": problems}

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for roster in (teams, state.get("teams") or {}):
        roster.pop(team_key, None)
    state.setdefault("deleted_teams", []).append(
        {"team": team_key, "identifier": str(identifier), "at": stamp})
    from config.config_ops import write_text_atomic
    document.absorb(state)
    document.save()
    write_text_atomic(comp_dir / "teams.json", json.dumps(remaining, indent=2))
    log(f"  Team '{team_key}' removed: clones destroyed, deactivated in Quotient, "
        f"logins revoked. {len(remaining)} team(s) remain.")
    return {"clean": True, "problems": []}
