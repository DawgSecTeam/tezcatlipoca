"""Remote access: the engine becomes a headscale subnet router; participants reach only their own team's network."""

import base64
import json
import os
import re
import subprocess
import time
from pathlib import Path

from common.constants import comp_slug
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
# Two views of ONE file: the host's /home/sysadmin/headscale/config is the container's
# /etc/headscale (docker mount). Reads/writes go through the HOST path (the SSH helper
# lands on the host, where the container path does not exist — run-43b70a7f); the
# headscale CLI runs INSIDE the container (docker exec), so its --file argument must be
# the container path (run-ecd1bb6f: a host path there reads as missing).
POLICY_FILE = "/home/sysadmin/headscale/config/acl.hujson"
POLICY_FILE_IN_CONTAINER = "/etc/headscale/acl.hujson"

PERSON_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


def team_subnet(identifier):
    return f"192.168.{identifier}.0/24"


def team_tag(comp_id, identifier):
    return f"tag:comp-{comp_id}-team-{identifier}"


def router_node_name(comp_id, run_id=""):
    # A competition name with a space ("CDE 2026") is not a hostname; tailscale
    # rejects it outright (live: cde-2026 deploy, 2026-10-19).
    suffix = "".join(c for c in str(run_id or "").lower().removeprefix("run-")
                     if c in "0123456789abcdef")[:8]
    return f"eng-{comp_slug(comp_id)}-{suffix}" if suffix else f"eng-{comp_slug(comp_id)}"


def load_roster(comp_dir):
    # people.json: {"team1": ["alice", ...]}, optional. Names become headscale usernames and argv fragments, so validated hard: [a-z0-9._-], unique, and a known team.
    path = Path(comp_dir) / "people.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except ValueError as e:
        raise SystemExit(f"  ERROR: people.json is not valid JSON: {e}")
    if not isinstance(raw, dict):
        raise SystemExit("  ERROR: people.json must be an object of {team: [people]}")
    seen = set()
    roster = {}
    for team, people in raw.items():
        if not isinstance(people, list) or not all(isinstance(p, str) for p in people):
            raise SystemExit(f"  ERROR: people.json[{team!r}] must be a list of names")
        cleaned = []
        for person in people:
            name = person.strip().lower().replace(" ", "-")
            if not PERSON_RE.match(name):
                raise SystemExit(
                    f"  ERROR: people.json[{team!r}] name {person!r} is not usable as a "
                    f"headscale username (lowercase letters/digits/._- only)")
            if name in seen:
                raise SystemExit(f"  ERROR: person {name!r} appears twice in people.json")
            seen.add(name)
            cleaned.append(name)
        roster[team] = cleaned
    return roster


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
    # Grants in the LIVE policy that this module did not generate (i.e. not the
    # full-access row and not comp-* rows): club-wide grants such as
    # team-friends/alumni -> 192.168.100.0/24. render_policy used to regenerate
    # the file from scratch and silently drop them (2026-10-23: 3rd occurrence,
    # team-friends default-DENIED until hand-restored) — so every re-apply now
    # re-emits them verbatim. A read failure is fatal: rendering without them
    # would just re-strip the policy.
    policy = _read_live_policy()
    groups = {name: members for name, members in (policy.get("groups") or {}).items()
              if name != "group:full-access"}
    preserved = []
    for g in policy.get("grants", []):
        srcs = g.get("src", [])
        if "group:full-access" in srcs or any(s.startswith("comp-") for s in srcs):
            continue  # this module owns those rows
        # A group the live policy no longer DEFINES cannot be re-emitted -- headscale
        # refuses the entire file ('group not defined in policy: group:alumni'). But a
        # grant often names SEVERAL groups in one row (the club row is
        # ["group:team-friends", "group:alumni"] -> 192.168.100.0/24), so dropping the
        # row because ONE name is gone silently revokes the survivors' access -- exactly
        # the regression this function exists to prevent (2026-10-23: team-friends
        # default-DENIED until hand-restored). Narrow the row instead: keep every source
        # that still resolves, drop only the dead names, and drop the row only when
        # nothing is left (a grant with no source can never match).
        live_srcs = [s for s in srcs if not s.startswith("group:") or s in groups]
        dead = [s for s in srcs if s not in live_srcs]
        if dead:
            print(f"  dropping undefined group(s) {dead} from a preserved grant {srcs}")
        if not live_srcs:
            print(f"  dropping a preserved grant with no live source: {srcs}")
            continue
        preserved.append({**g, "src": live_srcs})
    return groups, preserved


def _read_live_policy():
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    r = _hs_ssh(f"sudo -S -p '' cat {POLICY_FILE}", pw, input_text=pw + "\n",
                check=False)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit(f"  ERROR: cannot read live headscale policy {POLICY_FILE} "
                         f"before re-render — refusing to regenerate without the "
                         f"externally-managed grants (would re-strip the policy)")
    try:
        return json.loads(_strip_hujson(r.stdout))
    except ValueError as e:
        raise SystemExit(f"  ERROR: live headscale policy {POLICY_FILE} does not "
                         f"parse as huJSON: {e}")


def render_policy(full_access_users, comps, preserved_grants=None, preserved_groups=None):
    # The WHOLE headscale ACL policy, regenerated every time; this module is the only writer of acl.hujson.
    # Grants key on the participant USERNAME, not a node tag: headscale v0.29 builds routers' packet
    # filters for user sources but NOT tag sources, so a tag-sourced dial black-holes elsewhere.
    # preserved_grants: externally-managed grants (e.g. team-friends -> 192.168.100.0/24)
    # carried over verbatim from the live policy — never dropped by a re-render.
    # preserved_groups: those grants' group definitions, for the same reason — a grant
    # naming group:team-friends without the group's members is refused by policy check.
    out = []
    out.append("{")
    out.append("  // Managed by tezcatlipoca (remote_access_ops.render_policy) — do not")
    out.append("  // hand-edit: regenerated from tezcatlipoca-remote-access.json on every")
    out.append("  // deploy/teardown that touches remote access. Foundation behavior:")
    out.append("  // the tailnet ran with NO policy (allow-all) before the first seed; the")
    out.append("  // full-access grant preserves that for the pre-existing users.")
    users = ", ".join(f'"{u}"' for u in full_access_users)
    group_rows = [f'"group:full-access": [{users},]']
    # A preserved grant may name a group the live file never defined (the roster and the
    # groups block are edited by different hands). headscale refuses the whole policy for an
    # undefined group -- 'group not defined in policy: "group:alumni"' (run-06274eab) -- so
    # every group a grant references is defined here, defaulting to no members. Undefined and
    # empty mean the same thing to headscale, so this cannot grant anyone access.
    definitions = dict(preserved_groups or {})
    for grant in (preserved_grants or []):
        for src_name in grant.get("src") or []:
            if isinstance(src_name, str) and src_name.startswith("group:"):
                definitions.setdefault(src_name, [])

    for name, members in sorted(definitions.items()):
        # An EMPTY group must render as [] — the members form carries a trailing comma
        # ([m,] for huJSON leniency) which degenerates to [,] when empty, and huJSON
        # refuses that ("invalid character ',' at start of value", run-ee52bf26).
        # Dropping the group instead stranded every grant naming it ("group not
        # defined in policy", run-e9fdca98). An empty group is VALID headscale
        # (verified live: {"group:alumni": []} passes policy check), so it stays,
        # written without the trailing comma.
        row = ", ".join(f'"{m}"' for m in members)
        group_rows.append(f'"{name}": [{row}]')
    out.append("  \"groups\": {" + ", ".join(group_rows) + "},")
    out.append("  \"tagOwners\": {")
    out.append('    "tag:range-router": ["cyberrange-infra@"],')
    out.append("  },")
    out.append('  "autoApprovers": {"routes": {"192.168.0.0/16": ["tag:range-router"]}},')
    out.append('  "grants": [')
    out.append('    {"src": ["group:full-access"], "dst": ["*"], "ip": ["*"]},')
    for g in (preserved_grants or []):
        out.append(f"    {json.dumps(g)},")
    for comp in sorted(comps, key=lambda c: c["comp_id"]):
        ip = str(comp["engine_ip"])
        scoreboard = f'"{ip if "." in ip else "10.0.0." + ip}"'
        user_prefix = comp.get("user_prefix") or comp["comp_id"]
        for team in sorted(comp["teams"], key=lambda t: str(t["identifier"])):
            if not team["participants"]:
                continue
            srcs = ", ".join(f'"comp-{user_prefix}-{p}@"'
                             for p in sorted(team["participants"]))
            out.append(f'    {{"src": [{srcs}], '
                       f'"dst": ["{team_subnet(team["identifier"])}"], "ip": ["*"]}},')
            out.append(f'    {{"src": [{srcs}], "dst": [{scoreboard}], "ip": ["80"]}},')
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
    # entries: [{"person","team","key"}].
    lines = [f"# {comp_id} — remote access enrollment",
             "",
             "Each command enrolls ONE device as that person. A key is single-use:",
             "a second device needs a fresh key (re-run the deploy step or mint one",
             "with `headscale preauthkeys create`).",
             ""]
    for e in entries:
        lines.append(f"## {e['person']} (team {e['team']})")
        lines.append("")
        lines.append("```")
        # --accept-routes: the team /24 is a subnet route on the engine; without it the
        # participant sees the router in the netmap but cannot reach a single box (validated
        # on the headscale VPS: `tailscale ping 192.168.107.1` said "no matching peer").
        lines.append(f"tailscale up --login-server {server_url} --authkey {e['key']} "
                     f"--accept-routes")
        lines.append("```")
        lines.append("")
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


def _hs_ssh(cmd, password, input_text="", timeout=90, check=True, capture=True):
    # `cmd` runs under `sudo -S` with the password on stdin (sysadmin has passworded sudo).
    env = _headscale_env()
    argv = ["sshpass", "-p", password, "ssh",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
            f"{env['TEZ_HEADSCALE_SSH_USER']}@{env['TEZ_HEADSCALE_SSH_HOST']}", cmd]
    # The headscale host is across the lab's WAN, which flaps for tens of seconds at a time: an
    # ssh transport failure (255) here killed a deploy that had already built its engine
    # (run-14b03417). Retry transport failures only — a wrong password or a refused command is
    # not a flap and must fail immediately.
    for attempt in range(1, _HS_SSH_ATTEMPTS + 1):
        r = subprocess.run(argv, input=input_text, text=capture, capture_output=capture,
                           timeout=timeout, check=False)
        if r.returncode == 0 or r.returncode != 255 or attempt == _HS_SSH_ATTEMPTS:
            break
        time.sleep(_HS_SSH_RETRY_DELAY)
    if check and r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, argv, r.stdout, r.stderr)
    return r


def hs_cli(args, timeout=90, check=True):
    # `headscale <args>` inside the container. `args` is a pre-validated single string — only
    # module-generated comp ids/person names reach it (PERSON_RE).
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    return _hs_ssh(f"sudo -S -p '' docker exec headscale headscale {args}", pw,
                   input_text=pw + "\n", timeout=timeout, check=check)


def hs_json(args, timeout=90, check=True):
    r = hs_cli(f"{args} -o json", timeout=timeout, check=check)
    return json.loads(r.stdout)


def _infra_user_id():
    # The router nodes' owning service user (TEZ_HEADSCALE_INFRA_USER).
    name = (config.active().headscale.infra_user or INFRA_USER_DEFAULT)
    for u in hs_json("users list"):
        if u.get("name") == name:
            return u["id"]
    raise SystemExit(f"  ERROR: headscale user '{name}' not found — create it once "
                     f"(`headscale users create {name}`) or point "
                     f"TEZ_HEADSCALE_INFRA_USER at the router-owner user.")


def _ensure_user(name):
    for u in hs_json("users list"):
        if u.get("name") == name:
            return u["id"]
    hs_cli(f"users create {name}")
    for u in hs_json("users list"):
        if u.get("name") == name:
            return u["id"]
    raise SystemExit(f"  ERROR: headscale users create {name} did not yield a user")


def _mint_preauth_key(user_id, tags, expiration):
    # `tags` None for an untagged key (node keeps its user identity), else a comma-separated list.
    args = f"preauthkeys create -u {user_id} --expiration {expiration}"
    if tags:
        args += f" --tags {tags}"
    out = hs_json(args)
    key = out.get("key")
    if not key:
        raise SystemExit(f"  ERROR: preauthkeys create returned no key material: "
                         f"{sorted(out)}")
    return key


def _read_policy_state():
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    r = _hs_ssh(f"sudo -S -p '' cat {POLICY_STATE_FILE}", pw, input_text=pw + "\n",
                check=False)
    if r.returncode == 0 and r.stdout.strip():
        return json.loads(r.stdout)
    # Seed on first contact: the foundation policy grants these users the tailnet's previous (allow-all) behavior.
    return {"full_access": [f"{u}@" for u in (INFRA_USER_DEFAULT, "hnasher1", "dipam1",
                                              "sdavis24", "ckegly")],
            "comps": {}}


def _write_policy_state(state):
    payload = json.dumps(state, indent=2, sort_keys=True)
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    remote = (f"cat > /tmp/tez-ra-state.json <<'TEZEOF'\n{payload}\nTEZEOF\n"
              f"sudo -S -p '' cp /tmp/tez-ra-state.json {POLICY_STATE_FILE}")
    _hs_ssh(remote, pw, input_text=pw + "\n", timeout=60)


def _apply_policy(full_access, comps):
    # Render, stage, validate, restart; the WireGuard data plane flows through a control-plane restart.
    env = _headscale_env()
    pw = env["TEZ_HEADSCALE_SSH_PASSWORD"]
    groups, preserved = _read_live_grants()
    policy = render_policy(full_access, comps, preserved_grants=preserved,
                           preserved_groups=groups)
    remote = (f"cat > /tmp/acl.next.hujson <<'TEZEOF'\n{policy}TEZEOF\n"
              f"sudo -S -p '' cp /tmp/acl.next.hujson /home/sysadmin/headscale/config/acl.hujson")
    _hs_ssh(remote, pw, input_text=pw + "\n", timeout=60)
    r = hs_cli(f"policy check --file {POLICY_FILE_IN_CONTAINER}", check=False)
    if r.returncode != 0:
        raise SystemExit(f"  ERROR: generated headscale policy failed validation:\n"
                         f"{r.stdout}{r.stderr}")
    hs_cli("policy get", timeout=30, check=False)  # smoke: CLI can read it
    _hs_ssh("sudo -S -p '' docker restart headscale", pw, input_text=pw + "\n", timeout=120)
    r = hs_cli("health", timeout=60, check=False)
    if r.returncode != 0:
        raise SystemExit("  ERROR: headscale did not come back healthy after policy "
                         "apply — check acl.hujson on the headscale host (rollback: "
                         "config.yaml.bak-tezcatlipoca-20261008 there).")


def policy_upsert_comp(comp_id, engine_ip, teams, *, policy_key="", user_prefix=""):
    # teams: [{"identifier", "participants"}] — insert/replace this comp's entry and re-apply.
    key = policy_key or comp_id
    state = _read_policy_state()
    entry = {"engine_ip": engine_ip, "teams": teams}
    if user_prefix and user_prefix != key:
        entry["user_prefix"] = user_prefix
    state.setdefault("comps", {})[key] = entry
    _write_policy_state(state)
    _apply_policy(state["full_access"], [dict(v, comp_id=k)
                                         for k, v in sorted(state["comps"].items())])


def route_conflicts(comp_id, planned_identifiers, *, router_name=""):
    # Advertised subnet routes from OTHER nodes overlapping this deploy's team subnets: two routers
    # advertising the same /24 are one HA route group, so this is a refusal. Our own router is excluded.
    ours = router_name or router_node_name(comp_id)
    conflicts = []
    entries = hs_json("nodes list-routes")
    for entry in entries:
        name = entry.get("name", "")
        if name == ours:
            continue
        live = set(entry.get("approved_routes") or []) | set(entry.get("subnet_routes") or [])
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


def enroll_engine_router(ctx, comp_id, all_identifiers, *, router_name=""):
    # Install (once) + enroll/update the engine as tag:range-router advertising every team subnet; a fresh single-use key each run is deliberate.
    server_url = config.require("headscale.url").rstrip("/")
    routes = ",".join(team_subnet(i) for i in all_identifiers)
    hostname = router_name or router_node_name(comp_id)
    if not engine_tailscale_enrolled(ctx, server_url):
        print("  Installing tailscale on the engine (first run)...")
        _engine_cmd(ctx, TAILSCALE_INSTALL_CMD, timeout=900, step="install tailscale")
        user_id = _infra_user_id()
        key = _mint_preauth_key(user_id, "tag:range-router", "12h")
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


def _comp_teams(ctx):
    # [{"identifier", "participants"}] for every team, participants from people.json.
    roster = load_roster(ctx.comp_dir)
    teams = []
    for team_key in sorted(ctx.teams):
        identifier = str(ctx.teams[team_key]["identifier"])
        participants = roster.get(team_key, [])
        teams.append({"identifier": identifier, "participants": participants})
    unknown = set(roster) - set(ctx.teams)
    if unknown:
        raise SystemExit(f"  ERROR: people.json names teams this competition does not "
                         f"have: {', '.join(sorted(unknown))} "
                         f"(known: {', '.join(sorted(ctx.teams))})")
    return teams


def setup_remote_access(ctx):
    env = _headscale_env()
    # Every identifier below (headscale user, node tag, policy key) is an identifier, not a
    # display name: slug once here so the policy/teardown agree with the deploy.
    comp_id = comp_slug(ctx.comp_name)
    run_id = getattr(ctx, "run_id", "") or ""
    run_suffix = "".join(c for c in str(run_id).lower().removeprefix("run-")
                         if c in "0123456789abcdef")[:8]
    scope_key = f"{comp_id}-{run_suffix}" if run_suffix else comp_id
    router_name = router_node_name(comp_id, run_id)
    platform = getattr(ctx, "platform", "") or "proxmox"
    teams = _comp_teams(ctx)
    all_ids = [t["identifier"] for t in teams]
    engine_ip = ctx.tf_ctx.get("scoring_engine_ip") or ctx.engine_mgmt_ip
    placement = ctx.placement or {}
    team_slots = placement.get("team_slots", {})
    team_keys_by_id = {str(ctx.teams[k]["identifier"]): k for k in ctx.teams}
    satellite_ids = [i for i in all_ids if team_slots.get(team_keys_by_id.get(i), 0) != 0]
    local_ids = [i for i in all_ids if i not in satellite_ids]

    print(f"  Remote access: enrolling engine router '{router_name}' at "
          f"{env['TEZ_HEADSCALE_URL']}")
    conflicts = route_conflicts(comp_id, all_ids, router_name=router_name)
    if conflicts:
        raise SystemExit(
            "  ERROR: headscale already has live subnet route(s) overlapping this "
            "competition's team subnets — two routers advertising the same /24 would "
            "cross-route each other's participants:\n    "
            + "\n    ".join(conflicts)
            + "\n  Tear down the other range first, or move this competition to "
              "disjoint team identifiers (TEZ_TEAM_IDENTIFIERS).")

    enroll_engine_router(ctx.tf_ctx, comp_id, all_ids, router_name=router_name)
    print("  Pushing range-remote-access units (tailnet->team SNAT: re-asserted on interface "
          "change, 30s timer fallback)...")
    push_remote_access_firewall(ctx.tf_ctx, ctx.engine_mgmt_ip, local_ids, satellite_ids,
                                platform=platform)

    entries = []
    for team in teams:
        for person in team["participants"]:
            user = f"comp-{scope_key}-{person}"
            uid = _ensure_user(user)
            ttl = config.active().headscale.key_ttl
            # Deliberately UNTAGGED: headscale v0.29 does not expand tag sources into routers'
            # packet filters, so the username is the grant key.
            key = _mint_preauth_key(uid, None, ttl)
            entries.append({"person": person, "team": team["identifier"], "key": key,
                            "user": user})
    policy_upsert_comp(comp_id, engine_ip,
                       [{"identifier": t["identifier"], "participants": t["participants"]}
                        for t in teams],
                       policy_key=scope_key, user_prefix=scope_key)

    out_dir = ctx.comp_dir / "remote-access"
    out_dir.mkdir(exist_ok=True)
    (out_dir / "enrollment.md").write_text(
        enrollment_markdown(comp_id, env["TEZ_HEADSCALE_URL"], entries))
    keys_path = out_dir / "keys.json"
    keys_path.write_text(json.dumps(entries, indent=2))
    os.chmod(keys_path, 0o600)

    ctx.state["remote_access"] = {
        "enabled": True,
        "comp_id": comp_id,
        "policy_key": scope_key,
        "engine_ip": engine_ip,
        "router_node": router_name,
        "teams": {team_keys_by_id[t["identifier"]]: t["identifier"] for t in teams},
        "participants": [e["user"] for e in entries],
    }
    print(f"  Remote access ready: {len(entries)} participant key(s) in "
          f"competitions/{comp_id}/remote-access/ (full access for pre-existing "
          f"users is untouched).")


def teardown_remote_access(comp_dir, state=None):
    # Destroy-path cleanup: warn-and-proceed. Reads the state document's `remote_access` record.
    if state is None:
        state = estate_state.load_flat(comp_dir)
    ra = (state or {}).get("remote_access")
    if not ra or not ra.get("enabled"):
        return
    comp_id = comp_slug(ra["comp_id"])
    print(f"\nCleaning up headscale remote access for '{comp_id}' (warn-and-proceed)...")
    try:
        for entry in hs_json("nodes list"):
            if entry.get("name") == ra.get("router_node") or entry.get(
                    "hostname") == ra.get("router_node"):
                hs_cli(f"nodes delete -i {entry['id']} --force")
                print(f"  Deleted headscale node '{ra['router_node']}' "
                      "(revokes the engine's tailnet key).")
    except (subprocess.SubprocessError, ValueError, OSError, KeyError) as e:
        print(f"  WARNING: could not delete the engine's headscale node: {e}")
    # headscale refuses `users destroy` while the user still owns nodes, so devices go first.
    owned_users = set(ra.get("participants") or [])
    policy_key = ra.get("policy_key") or comp_id
    try:
        prefix = f"comp-{policy_key}-"
        for entry in hs_json("nodes list"):
            owner = (entry.get("user") or {}).get("name") or ""
            if owner in owned_users or (not owned_users and owner.startswith(prefix)):
                hs_cli(f"nodes delete -i {entry['id']} --force")
                print(f"  Deleted participant device '{entry.get('name')}' "
                      f"(user {owner}).")
    except (subprocess.SubprocessError, ValueError, OSError, KeyError) as e:
        print(f"  WARNING: could not delete participant devices: {e}")
    for user in ra.get("participants", []):
        try:
            hs_cli(f"users destroy -n {user} --force")
            print(f"  Deleted headscale user '{user}'.")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"  WARNING: could not delete headscale user '{user}': {e}")
    try:
        state = _read_policy_state()
        if policy_key in state.get("comps", {}):
            del state["comps"][policy_key]
            _write_policy_state(state)
            _apply_policy(state["full_access"], [dict(v, comp_id=k)
                                                 for k, v in sorted(state["comps"].items())])
        print("  Removed this competition's ACL block (policy re-applied).")
    except (subprocess.SubprocessError, ValueError, OSError, SystemExit) as e:
        print(f"  WARNING: could not re-apply the headscale policy without this comp: {e}")


def verify_remote_access(state, comp_id, planned_identifiers):
    comp_id = comp_slug(comp_id)
    # Post-deploy check used by the verifier: returns (ok, problems[]). Config-presence level — a real participant-device probe is a manual step (docs).
    problems = []
    ra = (state or {}).get("remote_access") or {}
    if not ra.get("enabled"):
        return None, ["remote access not enabled for this deploy"]
    if ra.get("comp_id") != comp_id:
        problems.append(f"state names comp '{ra.get('comp_id')}', expected '{comp_id}'")
    try:
        found = route_conflicts(comp_id, planned_identifiers,
                                router_name=ra.get("router_node") or "")
    except (subprocess.SubprocessError, ValueError, OSError) as e:
        return None, [f"headscale unreachable for route check: {e}"]
    if found:
        problems.append("our team subnets are ALSO advertised elsewhere: " + "; ".join(found))
    # autoApprovers act on the advertisement, not before it: a read taken straight after the
    # deploy's `tailscale set --advertise-routes` can precede approval and read a healthy router
    # as unapproved (live 2026-11-28, tiny-linux: verify failed the team subnet, and the same
    # node showed it SERVING minutes later).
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
        # A rebuilt engine re-enrolls as a NEW headscale node and the old registration survives
        # under the same hostname; the router this deploy made is the one advertising this run's
        # subnets (live 2026-11-28, tiny-linux: a stale offline 121-run node shadowed the live one,
        # whose /24 was SERVING).
        current = [e for e in ours
                   if {team_subnet(i) for i in planned_identifiers}
                   & set(e.get("available_routes") or [])]
        serving = set().union(*(set(e.get("subnet_routes") or []) for e in current or ours))
        missing = [i for i in planned_identifiers if team_subnet(i) not in serving]
        if not missing:
            break
        if time.time() >= deadline:
            problems.extend(f"team subnet 192.168.{i}.0/24 not SERVING on the router "
                            f"(advertised but not approved?)" for i in missing)
            break
        time.sleep(ROUTE_POLL_S)
    try:
        policy_text = hs_cli("policy get", check=False).stdout
    except (subprocess.SubprocessError, OSError) as e:
        return None, [f"headscale unreachable for policy check: {e}"]
    for user in ra.get("participants", []):
        if f'"{user}@"' not in policy_text:
            problems.append(f"policy does not carry this comp's grant for {user}")
    return (not problems), problems
