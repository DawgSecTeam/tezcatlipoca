"""Remote access: the engine becomes a headscale subnet router; participants reach only their own team's network."""

import base64
import fcntl
import ipaddress
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from common.constants import comp_slug
from common.fs import write_text_atomic
from estate import state as estate_state
from estate import config

TAILSCALE_INSTALL = "curl -fsSL https://tailscale.com/install.sh | sh"
# headscale approves an advertised route through the policy's autoApprovers asynchronously.
ROUTE_SETTLE_S = 90
ROUTE_POLL_S = 10
# A freshly cloned engine's cloud-init + unattended-upgrades hold the dpkg locks for minutes and the installer's apt-get dies on them, so wait the locks out first, then install.
TAILSCALE_INSTALL_CMD = (
    "sudo cloud-init status --wait >/dev/null 2>&1 || true; "
    "for i in $(seq 1 120); do "
    "sudo flock -n /var/lib/dpkg/lock-frontend -c true 2>/dev/null && "
    "sudo flock -n /var/lib/dpkg/lock -c true 2>/dev/null && break; "
    "sleep 5; done; "
    "for i in 1 2 3; do command -v tailscale >/dev/null && break; "
    f"sudo {TAILSCALE_INSTALL} > /tmp/ts-install.log 2>&1 || true; sleep 15; done; "
    "command -v tailscale >/dev/null || { echo 'tailscale install failed:'; "
    "cat /tmp/ts-install.log; exit 127; }; tailscale version")
TAILNET_SRC = "100.64.0.0/10"
INFRA_USER_DEFAULT = "cyberrange-infra"
POLICY_STATE_FILE = "/home/sysadmin/headscale/config/tezcatlipoca-remote-access.json"
# Host path is used over SSH; container path is passed to `docker exec headscale ... --file`.
POLICY_FILE = "/home/sysadmin/headscale/config/acl.hujson"
POLICY_FILE_IN_CONTAINER = "/etc/headscale/acl.hujson"

def team_subnet(identifier):
    return f"192.168.{identifier}.0/24"


def _team_user(policy_key, identifier):
    return f"comp-{policy_key}-team-{identifier}"


def router_node_name(comp_id, run_id=""):
    # Tailscale rejects hostnames containing spaces.
    suffix = "".join(c for c in str(run_id or "").lower().removeprefix("run-")
                     if c in "0123456789abcdef")[:8]
    return f"eng-{comp_slug(comp_id)}-{suffix}" if suffix else f"eng-{comp_slug(comp_id)}"


def _strip_hujson(text):
    # acl.hujson is huJSON: // comments (own lines) + trailing commas. Strict
    # json.loads chokes on both; strip them the same way headscale-ldap-sync does.
    lines = []
    for ln in text.splitlines():
        in_str, i, res = False, 0, []
        while i < len(ln):
            ch = ln[i]
            if ch == '"' and (i == 0 or ln[i - 1] != "\\"):
                in_str = not in_str
            if not in_str and ln[i:i + 2] == "//":
                break
            res.append(ch)
            i += 1
        lines.append("".join(res))
    return re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))


def _read_live_grants():
    # Preserve externally-managed grants (anything other than full-access and comp-*) and
    # every other top-level policy key verbatim; fail closed if the live policy cannot be
    # read so re-rendering never strips them.
    policy = _read_live_policy()
    groups = {name: members for name, members in (policy.get("groups") or {}).items()
              if name != "group:full-access"}
    preserved = []
    for g in policy.get("grants", []):
        srcs = g.get("src", [])
        if "group:full-access" in srcs or any(s.startswith("comp-") for s in srcs):
            continue  # this module owns those rows
        # Narrow multi-group grants to groups still defined in the live policy (headscale refuses
        # undefined groups), dropping the whole row only if no live source remains.
        live_srcs = [s for s in srcs if not s.startswith("group:") or s in groups]
        dead = [s for s in srcs if s not in live_srcs]
        if dead:
            print(f"  dropping undefined group(s) {dead} from a preserved grant {srcs}")
        if not live_srcs:
            print(f"  dropping a preserved grant with no live source: {srcs}")
            continue
        preserved.append({**g, "src": live_srcs})
    # groups/grants render from their own sources; every other top-level key rides along
    # for render_policy to merge (acls, tagOwners, autoApprovers, and anything else).
    return groups, preserved, {k: v for k, v in policy.items()
                               if k not in ("groups", "grants")}


def _read_live_policy():
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    r = _hs_ssh(f"sudo -S -p '' cat {POLICY_FILE}", pw, input_text=pw + "\n",
                check=False)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit(f"  ERROR: cannot read live headscale policy {POLICY_FILE} "
                         f"before re-render — refusing to regenerate without the "
                         f"externally-managed policy keys (would re-strip the policy)")
    try:
        return json.loads(_strip_hujson(r.stdout))
    except ValueError as e:
        raise SystemExit(f"  ERROR: live headscale policy {POLICY_FILE} does not "
                         f"parse as huJSON: {e}")


def render_policy(full_access_users, comps, preserved_grants=None, preserved_groups=None,
                  preserved_keys=None):
    # The WHOLE headscale ACL policy, regenerated every time; this module is the only writer of acl.hujson.
    # Grants key on the participant USERNAME, not a node tag: headscale v0.29 builds routers' packet
    # filters for user sources but NOT tag sources, so a tag-sourced dial black-holes elsewhere.
    # preserved_grants: externally-managed grants (e.g. team-friends -> 192.168.100.0/24)
    # carried over verbatim from the live policy — never dropped by a re-render.
    # preserved_groups: those grants' group definitions, for the same reason — a grant
    # naming group:team-friends without the group's members is refused by policy check.
    # preserved_keys: every other top-level key from the live policy (acls, tagOwners,
    # autoApprovers, hosts, ...), merged verbatim — grants cannot express CIDR acls, and
    # a grants-only rewrite silently revokes them. Only our own entries are added when
    # the live file lacks them.
    out = []
    out.append("{")
    out.append("  // Managed by tezcatlipoca (remote_access_ops.render_policy) — do not")
    out.append("  // hand-edit: regenerated from tezcatlipoca-remote-access.json on every")
    out.append("  // deploy/teardown that touches remote access. Foundation behavior:")
    out.append("  // the tailnet ran with NO policy (allow-all) before the first seed; the")
    out.append("  // full-access grant preserves that for the pre-existing users.")
    users = ", ".join(f'"{u}"' for u in full_access_users)
    group_rows = [f'"group:full-access": [{users}]']
    # Ensure every group referenced by a preserved grant is defined (headscale refuses undefined groups).
    definitions = dict(preserved_groups or {})
    for grant in (preserved_grants or []):
        for src_name in grant.get("src") or []:
            if isinstance(src_name, str) and src_name.startswith("group:"):
                definitions.setdefault(src_name, [])

    for name, members in sorted(definitions.items()):
        # Empty groups must render as [] (no trailing comma) so huJSON and headscale both accept them.
        row = ", ".join(f'"{m}"' for m in members)
        group_rows.append(f'"{name}": [{row}]')
    out.append("  \"groups\": {" + ", ".join(group_rows) + "},")
    keys = dict(preserved_keys or {})
    # The router's preauth key is minted by the infra user, so it must own
    # tag:range-router; live owners survive and ours is added if absent.
    infra = config.active().headscale.infra_user or INFRA_USER_DEFAULT
    owners = {tag: list(users) for tag, users in
              (keys.pop("tagOwners", None) or {}).items()}
    router_owners = owners.setdefault("tag:range-router", [])
    if infra + "@" not in router_owners:
        router_owners.append(infra + "@")
    out.append(f'  "tagOwners": {json.dumps(owners)},')
    # Live routes (CIDRs this module does not advertise) survive; our range-router
    # approval is added to each managed route instead of replacing its tag list.
    auto = keys.pop("autoApprovers", None) or {}
    routes = {cidr: list(tags) for cidr, tags in (auto.get("routes") or {}).items()}
    for cidr in ["192.168.0.0/16"] + [f"{c['engine_ip']}/32" for c in comps]:
        tags = routes.setdefault(cidr, [])
        if "tag:range-router" not in tags:
            tags.append("tag:range-router")
    out.append(f'  "autoApprovers": {json.dumps({**auto, "routes": routes})},')
    if "acls" in keys:
        out.append(f'  "acls": {json.dumps(keys.pop("acls"))},')
    for key in sorted(keys):
        out.append(f'  {json.dumps(key)}: {json.dumps(keys[key])},')
    out.append('  "grants": [')
    out.append('    {"src": ["group:full-access"], "dst": ["*"], "ip": ["*"]},')
    for g in (preserved_grants or []):
        out.append(f"    {json.dumps(g)},")
    for comp in sorted(comps, key=lambda c: c["comp_id"]):
        for identifier in sorted(comp["identifiers"]):
            user = _team_user(comp["comp_id"], identifier)
            out.append(f'    {{"src": ["{user}@"], '
                       f'"dst": ["{team_subnet(identifier)}"], "ip": ["*"]}},')
            out.append(f'    {{"src": ["{user}@"], '
                       f'"dst": ["{comp["engine_ip"]}"], "ip": ["80"]}},')
    out.append("  ],")
    out.append("}")
    return "\n".join(out) + "\n"


def remote_access_firewall_script(local_ids, satellite_ids, engine_mgmt_ip,
                                  platform="proxmox"):
    # iptables-restore-free re-assert script for the ENGINE (idempotent -C || -A). Local teams:
    # SNAT to the engine's team gateway (.1 on Proxmox, .2 on GCP). Satellite teams: SNAT to
    # the ENGINE'S MGMT IP — the jump owns .1 there and its own rule finishes the job.
    from common.utils import engine_team_gateway
    lines = ["#!/bin/bash",
             "# Re-asserted on every interface change (range-remote-access-monitor.service) and "
             "every 30s as a fallback (range-remote-access.timer): tailnet -> team "
             "forwarding + gateway SNAT for headscale remote access.",
             f"iptables -C FORWARD -s {TAILNET_SRC} -d 192.168.0.0/16 -j ACCEPT 2>/dev/null || "
             f"iptables -A FORWARD -s {TAILNET_SRC} -d 192.168.0.0/16 -j ACCEPT"]
    for identifier in local_ids:
        gw = engine_team_gateway(identifier, platform)
        lines.append(
            f"iptables -t nat -C POSTROUTING -s {TAILNET_SRC} -d {team_subnet(identifier)} "
            f"-j SNAT --to-source {gw} 2>/dev/null || "
            f"iptables -t nat -A POSTROUTING -s {TAILNET_SRC} -d {team_subnet(identifier)} "
            f"-j SNAT --to-source {gw}")
    for identifier in satellite_ids:
        lines.append(
            f"iptables -t nat -C POSTROUTING -s {TAILNET_SRC} -d {team_subnet(identifier)} "
            f"-j SNAT --to-source {engine_mgmt_ip} 2>/dev/null || "
            f"iptables -t nat -A POSTROUTING -s {TAILNET_SRC} -d {team_subnet(identifier)} "
            f"-j SNAT --to-source {engine_mgmt_ip}")
    return "\n".join(lines) + "\n"


def remote_access_systemd_units():
    # Same re-assert pattern as range-firewall: Docker wipes iptables on restart, the timer re-asserts.
    service = ("[Unit]\n"
               "Description=Re-assert tailnet->team SNAT/forwarding (headscale remote access)\n"
               "After=docker.service\n"
               "\n"
               "[Service]\n"
               "Type=oneshot\n"
               "ExecStart=/usr/local/sbin/range-remote-access.sh\n")
    timer = ("[Unit]\n"
             "Description=Periodically re-assert tailnet->team SNAT/forwarding\n"
             "\n"
             "[Timer]\n"
             "OnBootSec=30\n"
             "OnUnitActiveSec=30\n"
             "\n"
             "[Install]\n"
             "WantedBy=timers.target\n")
    return service, timer


def remote_access_monitor_script():
    # The rebind-triggered re-assert: a tailscaled LinkChange [ips-changed] makes tailscaled
    # re-apply its ruleset and takes the POSTROUTING chain (the SNAT rules) with it, which the 30s
    # timer leaves broken inside every window. Watch the interface event itself.
    return ("#!/bin/bash\n"
            "while :; do\n"
            "  stdbuf -oL ip monitor address link | while read -r _event; do\n"
            "    /usr/local/sbin/range-remote-access.sh\n"
            "  done\n"
            "  sleep 5\n"
            "done\n")


def remote_access_monitor_unit():
    # Long-running: the trigger is an event (an interface address change), not a schedule.
    return ("[Unit]\n"
            "Description=Re-assert tailnet->team SNAT/forwarding when an interface changes "
            "(tailscaled rebind)\n"
            "After=docker.service network-online.target\n"
            "Wants=network-online.target\n"
            "\n"
            "[Service]\n"
            "ExecStart=/usr/local/sbin/range-remote-access-monitor.sh\n"
            "Restart=always\n"
            "RestartSec=5\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n")


def enrollment_markdown(comp_id, server_url, entries):
    lines = [f"# {comp_id} — remote access enrollment", "",
             "Share each command only with its team. Run it on each device before the key expires.",
             ""]
    for team, entry in entries.items():
        lines.extend([f"## {team}", "", f"Expires {entry['expires_at']}", "", "```",
                      f"tailscale up --login-server {server_url} --authkey {entry['key']} "
                      "--accept-routes", "```", ""])
    return "\n".join(lines)


def _headscale_env():
    # The headscale contract; a missing value is a deploy-stage failure.
    cfg = config.active()
    values = {"TEZ_HEADSCALE_URL": cfg.headscale.url,
              "TEZ_HEADSCALE_SSH_HOST": cfg.headscale.ssh_host,
              "TEZ_HEADSCALE_SSH_USER": cfg.headscale.ssh_user,
              "TEZ_HEADSCALE_SSH_PASSWORD": cfg.headscale.ssh_password}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SystemExit(
            f"  ERROR: remote access is enabled but {', '.join(missing)} not set. "
            f"Add the headscale block to the config profile (tezcatlipoca.example.toml "
            f"and docs/remote-access.md).")
    return values


_HS_SSH_ATTEMPTS = 3
# A flap runs ~10-20s; three tries spaced by this outlast one.
_HS_SSH_RETRY_DELAY = 10


def _headscale_known_hosts(host):
    """Pin the control-plane host key from the profile; a missing pin is a refusal."""
    key = (config.active().headscale.ssh_host_key or "").strip()
    if not key:
        if os.environ.get("TEZ_TEST_OFFLINE"):
            return None
        raise SystemExit(
            "  ERROR: remote access is enabled but headscale.ssh_host_key is not set. Read "
            "the VPS host key out of band (ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub on "
            "the host) and put `ssh-ed25519 AAAA...` in the profile; the channel carries the "
            "headscale control-plane credentials.")
    kh = Path.home() / ".tezcatlipoca" / "headscale_known_hosts"
    kh.parent.mkdir(parents=True, exist_ok=True)
    parts = key.split()
    entry = f"{host} {parts[0]} {parts[1]}" if len(parts) >= 2 else key
    write_text_atomic(kh, entry + "\n", mode=0o600)
    return kh


def _hs_ssh(cmd, password, input_text="", timeout=90, check=True, capture=True):
    # `cmd` runs under `sudo -S` with the password on stdin (sysadmin has passworded sudo).
    env = _headscale_env()
    known_hosts = _headscale_known_hosts(env["TEZ_HEADSCALE_SSH_HOST"])
    strict = (["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
               "-o", "GlobalKnownHostsFile=/dev/null"] if known_hosts
              else ["-o", "StrictHostKeyChecking=accept-new"])
    # sshpass -p puts the password in argv (world-readable /proc/<pid>/cmdline); -e reads SSHPASS.
    argv = ["sshpass", "-e", "ssh", *strict, "-o", "ConnectTimeout=15",
            f"{env['TEZ_HEADSCALE_SSH_USER']}@{env['TEZ_HEADSCALE_SSH_HOST']}", cmd]
    # Retry SSH transport failures (255) on WAN flaps; fail immediately on auth/command errors.
    sshpass_env = {**os.environ, "SSHPASS": password}
    for attempt in range(1, _HS_SSH_ATTEMPTS + 1):
        r = subprocess.run(argv, input=input_text, text=capture, capture_output=capture,
                           timeout=timeout, check=False, env=sshpass_env)
        if r.returncode == 0 or r.returncode != 255 or attempt == _HS_SSH_ATTEMPTS:
            break
        time.sleep(_HS_SSH_RETRY_DELAY)
    if check and r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, "Headscale SSH command", r.stdout, r.stderr)
    return r


def hs_cli(args, timeout=90, check=True):
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    return _hs_ssh(f"sudo -S -p '' docker exec headscale headscale {args}", pw,
                   input_text=pw + "\n", timeout=timeout, check=check)


def hs_json(args, timeout=90, check=True):
    r = hs_cli(f"{args} -o json", timeout=timeout, check=check)
    result = json.loads(r.stdout)
    return [] if result is None else result


def _ensure_user(name):
    for u in hs_json("users list"):
        if u.get("name") == name:
            return u["id"]
    hs_cli(f"users create {name}")
    for u in hs_json("users list"):
        if u.get("name") == name:
            return u["id"]
    raise SystemExit(f"  ERROR: headscale users create {name} did not yield a user")


def _key_expiration(key):
    # Headscale CLI uses Go's JSON encoding of protobuf timestamps.
    return datetime.fromtimestamp(key["expiration"]["seconds"], timezone.utc)


def _mint_preauth_key(user_id, tags, expiration, *, reusable=False):
    # `tags` None for an untagged key (node keeps its user identity), else a comma-separated list.
    args = f"preauthkeys create --expiration {expiration}"
    if user_id:
        args += f" -u {user_id}"
    if tags:
        args += f" --tags {tags}"
    if reusable:
        args += " --reusable"
    out = hs_json(args)
    key = out.get("key")
    if not key:
        raise SystemExit(f"  ERROR: preauthkeys create returned no key material: "
                         f"{sorted(out)}")
    return out


def _read_policy_state():
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    script = f"if test -e {POLICY_STATE_FILE}; then cat {POLICY_STATE_FILE}; fi"
    r = _hs_ssh(f"sudo -S -p '' sh -c '{script}'", pw, input_text=pw + "\n")
    if r.stdout.strip():
        return json.loads(r.stdout)
    policy = _read_live_policy()
    return {"full_access": (policy.get("groups") or {}).get("group:full-access", []),
            "comps": {}}


def _write_policy_state(state):
    payload = json.dumps(state, indent=2, sort_keys=True)
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    remote = (f"cat > /tmp/tez-ra-state.json <<'TEZEOF'\n{payload}\nTEZEOF\n"
              f"sudo -S -p '' install -m 600 /tmp/tez-ra-state.json {POLICY_STATE_FILE}.next && "
              f"sudo -n mv {POLICY_STATE_FILE}.next {POLICY_STATE_FILE}")
    _hs_ssh(remote, pw, input_text=pw + "\n", timeout=60)


def _apply_policy(full_access, comps):
    # Validate inside the container before replacing the active policy.
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    groups, preserved, keys = _read_live_grants()
    policy = render_policy(full_access, comps, preserved_grants=preserved,
                           preserved_groups=groups, preserved_keys=keys)
    remote = (f"cat > /tmp/acl.next.hujson <<'TEZEOF'\n{policy}TEZEOF\n"
              f"sudo -S -p '' cp /tmp/acl.next.hujson {POLICY_FILE}.next")
    _hs_ssh(remote, pw, input_text=pw + "\n", timeout=60)
    r = hs_cli(f"policy check --file {POLICY_FILE_IN_CONTAINER}.next", check=False)
    if r.returncode != 0:
        raise SystemExit(f"  ERROR: generated headscale policy failed validation:\n"
                         f"{r.stdout}{r.stderr}")
    remote = (f"sudo -S -p '' sh -c 'mv {POLICY_FILE}.next {POLICY_FILE} && "
              "docker kill --signal HUP headscale'")
    _hs_ssh(remote, pw, input_text=pw + "\n")
    live = hs_cli("policy get").stdout
    if json.loads(_strip_hujson(live)) != json.loads(_strip_hujson(policy)):
        raise SystemExit("  ERROR: Headscale did not load the staged team policy")


@contextmanager
def _policy_lock():
    path = Path.home() / ".tezcatlipoca" / "headscale-policy.lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _update_policy(state, policy_key, entry):
    if entry is None:
        state["comps"].pop(policy_key, None)
    else:
        state["comps"][policy_key] = entry
    _write_policy_state(state)
    _apply_policy(state["full_access"], [dict(v, comp_id=k)
                                         for k, v in sorted(state["comps"].items())])


def route_conflicts(comp_id, planned_identifiers, *, router_name="", scoreboard_ip=""):
    # Advertised subnet routes from OTHER nodes overlapping this deploy's team subnets: two routers
    # advertising the same /24 are one HA route group, so this is a refusal. Our own router is excluded.
    ours = router_name or router_node_name(comp_id)
    conflicts = []
    entries = hs_json("nodes list-routes")
    for entry in entries:
        name = entry.get("name", "")
        if name == ours:
            continue
        live = set().union(*(entry.get(k) or [] for k in
                             ("available_routes", "approved_routes", "subnet_routes")))
        if scoreboard_ip and f"{scoreboard_ip}/32" in live:
            conflicts.append(f"scoreboard {scoreboard_ip}/32 advertised by {name!r}")
        for identifier in planned_identifiers:
            subnet = team_subnet(identifier)
            if subnet in live:
                conflicts.append(f"192.168.{identifier}.0/24 advertised by '{name}'")
    return conflicts


def _engine_cmd(ctx, cmd, **kw):
    from engine.engine_cmd_ops import _run_engine_cmd
    return _run_engine_cmd(ctx, cmd, **kw)


def engine_tailscale_enrolled(ctx, server_url):
    # True when the engine's tailscaled is Running against OUR control server; `status --json`
    # reports it as CurrentTailnet.Name on newer versions, ControlURL on older ones.
    r = _engine_cmd(ctx, "sudo tailscale status --json 2>/dev/null || true",
                    check=False, timeout=30, capture=True, step="tailscale status")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        return False
    if data.get("BackendState") != "Running":
        return False
    tailnet = data.get("CurrentTailnet") or {}
    host = server_url.rstrip("/").removeprefix("https://").removeprefix("http://")
    control_url = (tailnet.get("ControlURL") or "").rstrip("/")
    return host in (control_url, (tailnet.get("Name") or "").rstrip("/"))


def enroll_engine_router(ctx, comp_id, all_identifiers, *, router_name="", scoreboard_ip="", record_key=None):
    # Install (once) + enroll/update the engine as tag:range-router advertising every team subnet; a fresh single-use key each run is deliberate.
    server_url = config.require("headscale.url").rstrip("/")
    subnets = [team_subnet(i) for i in all_identifiers]
    if scoreboard_ip:
        subnets.append(f"{scoreboard_ip}/32")
    routes = ",".join(subnets)
    hostname = router_name or router_node_name(comp_id)
    if not engine_tailscale_enrolled(ctx, server_url):
        print("  Installing tailscale on the engine (first run)...")
        _engine_cmd(ctx, TAILSCALE_INSTALL_CMD, timeout=900, step="install tailscale")
        minted = _mint_preauth_key(None, "tag:range-router", "12h")
        if record_key:
            record_key(minted["id"])
        key = minted["key"]
        print(f"  Enrolling engine as headscale node '{hostname}' "
              f"({len(all_identifiers)} team subnets)...")
        _engine_cmd(ctx,
                    f"sudo tailscale up --login-server={server_url} --authkey={key} "
                    f"--hostname={hostname} --advertise-routes={routes} --accept-dns=false",
                    timeout=180, step="tailscale up")
    else:
        print(f"  Engine already enrolled — updating advertised routes "
              f"({len(all_identifiers)} team subnets)...")
        _engine_cmd(ctx, f"sudo tailscale set --advertise-routes={routes}",
                    timeout=60, step="tailscale set routes")
    _engine_cmd(ctx, "sudo tailscale status | head -2", timeout=30,
                step="tailscale status confirm")


def push_remote_access_firewall(tf_ctx, engine_mgmt_ip, local_ids, satellite_ids,
                                platform="proxmox"):
    # A separate unit from the template's range-firewall.sh so the engine template hash never moves;
    # `tf_ctx` is the engine connection dict every engine SSH hop takes.
    script = remote_access_firewall_script(local_ids, satellite_ids, engine_mgmt_ip,
                                           platform=platform)
    service, timer = remote_access_systemd_units()
    monitor_script = remote_access_monitor_script()
    monitor_unit = remote_access_monitor_unit()
    s_b64 = base64.b64encode(script.encode()).decode()
    svc_b64 = base64.b64encode(service.encode()).decode()
    tmr_b64 = base64.b64encode(timer.encode()).decode()
    mon_b64 = base64.b64encode(monitor_script.encode()).decode()
    monu_b64 = base64.b64encode(monitor_unit.encode()).decode()
    _engine_cmd(tf_ctx, (
        f"echo '{s_b64}' | base64 -d | sudo tee /usr/local/sbin/range-remote-access.sh "
        f"> /dev/null && sudo chmod +x /usr/local/sbin/range-remote-access.sh && "
        f"echo '{mon_b64}' | base64 -d | sudo tee "
        f"/usr/local/sbin/range-remote-access-monitor.sh > /dev/null && "
        f"sudo chmod +x /usr/local/sbin/range-remote-access-monitor.sh && "
        f"echo '{svc_b64}' | base64 -d | sudo tee /etc/systemd/system/range-remote-access.service "
        f"> /dev/null && "
        f"echo '{tmr_b64}' | base64 -d | sudo tee /etc/systemd/system/range-remote-access.timer "
        f"> /dev/null && "
        f"echo '{monu_b64}' | base64 -d | sudo tee "
        f"/etc/systemd/system/range-remote-access-monitor.service > /dev/null && "
        "sudo systemctl daemon-reload && sudo systemctl enable --now "
        "range-remote-access.timer range-remote-access-monitor.service"
    ), timeout=30, step="install range-remote-access units")
    _engine_cmd(tf_ctx, "sudo /usr/local/sbin/range-remote-access.sh && "
                        "sudo iptables -t nat -S POSTROUTING | grep -c SNAT || true",
                timeout=30, step="assert remote-access SNAT rules")


def require_team_policy(policy):
    if any("identifiers" not in comp for comp in policy["comps"].values()):
        raise SystemExit("  ERROR: team VPN enrollment requires a Headscale instance without legacy range enrollments")


def setup_remote_access(ctx):
    env = _headscale_env()
    comp_id = comp_slug(ctx.comp_name)
    if not re.fullmatch(r"run-[0-9a-f]{8}", ctx.run_id):
        raise SystemExit("  ERROR: remote access requires a deploy run id")
    scope_key = f"{comp_id}-{ctx.run_id.removeprefix('run-')}"
    router_name = router_node_name(comp_id, ctx.run_id)
    platform = getattr(ctx, "platform", "") or "proxmox"
    teams = {team: str(data["identifier"]) for team, data in sorted(ctx.teams.items())}
    all_ids = list(teams.values())
    engine_ip = str(ipaddress.IPv4Address(ctx.tf_ctx["scoring_engine_ip"]))
    team_slots = (ctx.placement or {}).get("team_slots", {})
    satellite_ids = [identifier for team, identifier in teams.items() if team_slots.get(team, 0) != 0]
    local_ids = [i for i in all_ids if i not in satellite_ids]

    with _policy_lock():
        policy = _read_policy_state()
        require_team_policy(policy)
        conflicts = route_conflicts(comp_id, all_ids, router_name=router_name, scoreboard_ip=engine_ip)
        if conflicts:
            raise SystemExit("  ERROR: overlapping Headscale routes: " + "; ".join(conflicts))

        previous = ctx.state.get("remote_access") or {}
        ctx.state["remote_access"] = {
            "enabled": True, "comp_id": comp_id, "run_id": ctx.run_id,
            "policy_key": scope_key, "engine_ip": engine_ip, "router_node": router_name,
            "teams": teams,
            "router_key_ids": previous.get("router_key_ids", []) if previous.get("run_id") == ctx.run_id else [],
        }
        ctx.save_state()

        out_dir = ctx.comp_dir / "remote-access"
        out_dir.mkdir(exist_ok=True, mode=0o700)
        keys_path = out_dir / "keys.json"
        saved = json.loads(keys_path.read_text()) if keys_path.exists() else {}
        entries = saved.get("teams", {}) if isinstance(saved, dict) and saved.get("run_id") == ctx.run_id else {}
        for team, identifier in teams.items():
            user = _team_user(scope_key, identifier)
            uid = _ensure_user(user)
            if (entries.get(team) or {}).get("user") == user:
                continue
            # Headscale only returns the secret at creation. Revoke an orphaned key from
            # an interrupted mint before retrying with the same run-owned team identity.
            for orphan in hs_json("preauthkeys list"):
                if (orphan.get("user") or {}).get("name") == user:
                    hs_cli(f"preauthkeys delete -i {int(orphan['id'])}")
            key = _mint_preauth_key(uid, None, config.active().headscale.key_ttl, reusable=True)
            # A lost SSH response can cause the command itself to retry after a successful mint.
            for other in hs_json("preauthkeys list"):
                if other["id"] != key["id"] and (other.get("user") or {}).get("name") == user:
                    hs_cli(f"preauthkeys delete -i {int(other['id'])}")
            entries[team] = {"user": user, "key": key["key"], "key_id": str(key["id"]),
                             "expires_at": _key_expiration(key).isoformat()}
            write_text_atomic(keys_path, json.dumps({"run_id": ctx.run_id, "teams": entries}, indent=2))

        _update_policy(policy, scope_key, {"engine_ip": engine_ip, "identifiers": all_ids})
        def record_key(key_id):
            ctx.state["remote_access"]["router_key_ids"].append(key_id)
            ctx.save_state()

        enroll_engine_router(ctx.tf_ctx, comp_id, all_ids, router_name=router_name,
                             scoreboard_ip=engine_ip, record_key=record_key)

    push_remote_access_firewall(ctx.tf_ctx, ctx.engine_mgmt_ip, local_ids, satellite_ids,
                                platform=platform)
    write_text_atomic(out_dir / "enrollment.md",
                      enrollment_markdown(comp_id, env["TEZ_HEADSCALE_URL"], entries))
    print(f"  Remote access ready: {len(entries)} shared team keys.")


def teardown_remote_access(comp_dir, state=None):
    if state is None:
        state = estate_state.load_flat(comp_dir)
    ra = (state or {}).get("remote_access") or {}
    if not ra.get("enabled"):
        return []
    policy_key = ra.get("policy_key")
    run_id = state.get("run_id")
    if (not re.fullmatch(r"run-[0-9a-f]{8}", run_id or "") or ra.get("run_id") != run_id
            or policy_key != f"{comp_slug(ra.get('comp_id'))}-{run_id.removeprefix('run-')}"
            or ra.get("router_node") != router_node_name(ra.get("comp_id"), run_id)):
        return ["Headscale cleanup requires the recorded team enrollment and run id"]
    owned_users = {_team_user(policy_key, identifier) for identifier in ra["teams"].values()}
    try:
        with _policy_lock():
            policy = _read_policy_state()
            require_team_policy(policy)
            _update_policy(policy, policy_key, None)
            # Expire reusable keys before taking the device inventory so a team cannot
            # enroll a replacement device between the inventory and user deletion.
            for key in hs_json("preauthkeys list"):
                if (key.get("user") or {}).get("name") in owned_users:
                    hs_cli(f"preauthkeys expire -i {int(key['id'])}")
            for node in hs_json("nodes list"):
                owner = (node.get("user") or {}).get("name")
                router = ("tag:range-router" in node.get("tags", [])
                          and ra["router_node"] in (node.get("name"), node.get("hostname")))
                if owner in owned_users or router:
                    hs_cli(f"nodes delete -i {int(node['id'])} --force")
            for key in hs_json("preauthkeys list"):
                if key["id"] in ra.get("router_key_ids", []) and key.get("acl_tags") == ["tag:range-router"]:
                    hs_cli(f"preauthkeys delete -i {int(key['id'])}")
            for user in hs_json("users list"):
                if user["name"] in owned_users:
                    hs_cli(f"users destroy -i {int(user['id'])} --force")
    except (subprocess.SubprocessError, ValueError, OSError, KeyError, SystemExit) as exc:
        return [f"Headscale cleanup for {policy_key} failed ({type(exc).__name__})"]
    return []


def verify_remote_access(state, comp_id, planned_identifiers):
    comp_id = comp_slug(comp_id)
    # Post-deploy check used by the verifier: returns (ok, problems[]). Config-presence level — a real participant-device probe is a manual step (docs).
    problems = []
    ra = (state or {}).get("remote_access") or {}
    if not ra.get("enabled"):
        return None, ["remote access not enabled for this deploy"]
    if ra.get("comp_id") != comp_id:
        problems.append(f"state names comp '{ra.get('comp_id')}', expected '{comp_id}'")
    if not ra.get("policy_key") or ra.get("run_id") != state.get("run_id") or not ra.get("run_id"):
        return False, ["state does not carry this run’s team enrollment"]
    if set(ra.get("teams", {}).values()) != set(planned_identifiers):
        problems.append("recorded teams do not match the range placement")
    try:
        found = route_conflicts(comp_id, planned_identifiers,
                                router_name=ra.get("router_node") or "",
                                scoreboard_ip=ra.get("engine_ip") or "")
    except (subprocess.SubprocessError, ValueError, OSError) as e:
        return None, [f"headscale unreachable for route check: {e}"]
    if found:
        problems.append("our team subnets are ALSO advertised elsewhere: " + "; ".join(found))
    required_routes = {team_subnet(i) for i in planned_identifiers}
    if ra.get("engine_ip"):
        required_routes.add(f"{ra['engine_ip']}/32")
    # Wait briefly for autoApprovers to approve newly advertised routes.
    deadline = time.time() + ROUTE_SETTLE_S
    while True:
        try:
            entries = hs_json("nodes list-routes")
        except (subprocess.SubprocessError, ValueError, OSError) as e:
            return None, [f"headscale unreachable for route check: {e}"]
        ours = [e for e in entries if e.get("name") == ra.get("router_node")]
        if not ours:
            problems.append(f"router node '{ra.get('router_node')}' not registered")
            break
        # Prefer nodes advertising this run's routes so stale registrations under the same hostname don't shadow it.
        current = [e for e in ours
                   if required_routes & set(e.get("available_routes") or [])]
        serving = set().union(*(set(e.get("subnet_routes") or []) for e in current or ours))
        missing = sorted(required_routes - serving)
        if not missing:
            break
        if time.time() >= deadline:
            problems.extend(f"route {i} not SERVING on the router "
                            f"(advertised but not approved?)" for i in missing)
            break
        time.sleep(ROUTE_POLL_S)
    try:
        policy = json.loads(_strip_hujson(hs_cli("policy get").stdout))
        keys = hs_json("preauthkeys list")
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return None, [f"headscale unreachable for policy or key check: {type(e).__name__}"]
    for identifier in planned_identifiers:
        user = _team_user(ra["policy_key"], identifier)
        grants = [g for g in policy.get("grants", []) if f"{user}@" in g.get("src", [])]
        expected = {((team_subnet(identifier),), ("*",)), ((ra["engine_ip"],), ("80",))}
        if {(tuple(g.get("dst", [])), tuple(g.get("ip", []))) for g in grants} != expected:
            problems.append(f"policy does not carry the exclusive team and scoreboard grants for {user}")
        team_keys = [k for k in keys if (k.get("user") or {}).get("name") == user]
        if len(team_keys) != 1 or not team_keys[0].get("reusable") or not team_keys[0].get("expiration"):
            problems.append(f"{user} does not have exactly one reusable, expiring key")
        elif _key_expiration(team_keys[0]) <= datetime.now(timezone.utc):
            problems.append(f"{user}'s enrollment key has expired")
    return (not problems), problems
