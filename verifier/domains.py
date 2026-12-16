"""AD domain gate: DC serving the team domain, valid unique DomainSIDs, every member joined."""

import json
import shlex

from guests.domain_ops import team_domain
from infra.guest_exec import guest_agent_exec_root, guest_agent_exec_windows
from common.targets import vm_id_for
from common.utils import BOX_USERNAME_DEFAULT, MAX_CONCURRENCY, run_concurrent
from common.windows_ops import is_windows_template, ssh_windows

from verifier import context
from verifier.model import CheckError, gate_fail, gate_pass, gate_skip
from estate import config
from estate import state as estate_state


def _win_domain_ps(expected_accounts=("svc-support",)):
    accts = [str(a).replace("'", "''") for a in (expected_accounts or ("svc-support",))]
    if accts == ["svc-support"]:
        svc_expr = "[bool](Get-ADUser -Filter \"SamAccountName -eq 'svc-support'\" -ErrorAction Stop)"
    else:
        arr = ", ".join(f"'{a}'" for a in accts)
        svc_expr = (f"[bool](@(@({arr}) | Where-Object {{ -not (Get-ADUser -Filter "
                    f"\"SamAccountName -eq '$_'\" -ErrorAction SilentlyContinue) }}).Count -eq 0)")
    return (
        "$cs = Get-WmiObject Win32_ComputerSystem; "
        "'HOST=' + $env:COMPUTERNAME; "
        "'ROLE=' + $cs.DomainRole; 'DOMAIN=' + $cs.Domain; 'PARTOF=' + $cs.PartOfDomain; "
        "'MSID=' + (New-Object System.Security.Principal.NTAccount('Administrator'))"
        ".Translate([System.Security.Principal.SecurityIdentifier]).AccountDomainSid.Value; "
        "if ($cs.DomainRole -ge 4) { try { $d = Get-ADDomain -ErrorAction Stop; "
        "'DSID=' + $d.DomainSID.Value; 'DNSROOT=' + $d.DNSRoot; "
        f"'SVC=' + {svc_expr}; "
        "'PCS=' + ((Get-ADComputer -Filter * | Select-Object -ExpandProperty Name) -join ',') "
        "} catch { 'ADERR=' + $_.Exception.Message } }"
    )


_WIN_DOMAIN_PS = _win_domain_ps()


def _kv(out):
    return dict(l.split("=", 1) for l in (out or "").splitlines() if "=" in l)


def _valid_domain_sid(sid):
# S-1-5-21-<a>-<b>-<c> — a DOMAIN SID has exactly three sub-authorities and no
#     trailing RID (an 8-part value is an account SID, not a domain SID).
    parts = (sid or "").split("-")
    return (len(parts) == 7 and sid.startswith("S-1-5-21-")
            and all(p.isdigit() for p in parts[3:]))


def _member_trusted(job, kv, pcs_by_team):
# True/False/None: does the team's DC hold a machine account for this member? False = self-reported
#     joined but the DC holds no account (a dead trust, never a pass).
    if job["role"] != "member" or not pcs_by_team:
        return None
    accounts = pcs_by_team.get(job["team_key"])
    if accounts is None:
        return None
    host = (kv.get("HOST") or "").strip().upper() if kv else ""
    if not host:
        return None
    return host in accounts


def check_domains(comp_dir, teams, boxes, ctx=None):
# Domain gate: per team the DC answers Get-ADDomain with a valid DomainSID and svc-support exists,
#     and every member box is joined; DomainSIDs must be unique across teams (SKIP without domain_roles.json).
    roles_path = comp_dir / "domain_roles.json"
    if not roles_path.exists():
        print("  SKIP  — no domain_roles.json")
        return gate_skip("domains", "no domain_roles.json", gating=False)
    try:
        roles = json.loads(roles_path.read_text())
    except (OSError, ValueError) as e:
        print(f"  FAIL  domain_roles.json is unreadable/malformed ({str(e)[:80]})")
        return gate_fail("domains", "domain_roles.json unreadable/malformed")
    if not isinstance(roles, dict) or not all(
            isinstance(name, str) and isinstance(role, str)
            for name, role in roles.items()):
        print("  FAIL  domain_roles.json must map box names to 'dc' or 'member' strings")
        return gate_fail("domains", "domain_roles.json schema invalid")
    bad = {name: role for name, role in roles.items() if role not in ("dc", "member")}
    if bad:
        print("  FAIL  domain_roles.json has invalid role value(s): "
              + ", ".join(f"{name}={role!r}" for name, role in sorted(bad.items()))
              + " (expected 'dc' or 'member')")
        return gate_fail("domains", "domain_roles.json has invalid role values")
    default_node = config.active().proxmox.node
    # Box TYPES (boxes.json order = vmid order), not verify's per-team nakon machines.
    try:
        boxes = json.loads((comp_dir / "boxes.json").read_text())
    except (OSError, ValueError) as e:
        print(f"  FAIL  boxes.json is unreadable/malformed ({str(e)[:80]})")
        return gate_fail("domains", "boxes.json unreadable/malformed")
    idx = {b["name"]: i for i, b in enumerate(boxes)}
    unknown = [name for name in roles if name not in idx]
    if unknown:
        print("  FAIL  domain_roles.json names box(es) absent from boxes.json: "
              + ", ".join(sorted(unknown)))
        return gate_fail("domains", "domain_roles.json names unknown box(es)")
    if not teams:
        print("  FAIL  no teams loaded — nothing to check domain roles against")
        return gate_fail("domains", "no teams loaded")
    dc_name = next((n for n, r in roles.items() if r == "dc"), None)
    accts_path = comp_dir / "domain_accounts.json"
    expected_accts = ["svc-support"]
    if accts_path.exists():
        try:
            loaded = [a["username"] for a in json.loads(accts_path.read_text())
                      if isinstance(a, dict) and a.get("username")]
            if loaded:
                expected_accts = loaded
        except (OSError, ValueError):
            pass
    win_ps = _win_domain_ps(expected_accts)
    acct_label = ", ".join(expected_accts)
    from common.targets import load_targets, target_nodes
    box_nodes = target_nodes(comp_dir)
    # The deploy's persisted plan, not last_octet: a platform whose box band is offset (gcp's
    # engine owns each subnet's .2) has boxes one host later than boxes.json says.
    platform = (estate_state.read_flat(comp_dir) or {}).get("platform") or "proxmox"
    box_ips = ({(t["team_key"], t["box_name"]): t["ip"]
                for t in load_targets(comp_dir, teams, boxes)}
               if all("last_octet" in b for b in boxes) else {})
    ok = True
    domain_sids, machine_sids = {}, {}

    # Work units in the serial loop's exact order (sorted teams, then `roles` order). Bounded by
    # MAX_CONCURRENCY (8), not the per-box VM-work bound of 4: these are guest-agent calls on
    # per-VM virtio-serial channels, not Proxmox tasks.
    jobs = []
    for team_key, team in sorted(teams.items()):
        ident = team["identifier"]
        domain = team_domain(comp_dir, ident)
        for name, role in roles.items():
            jobs.append({
                "team_key": team_key, "ident": ident, "domain": domain,
                "name": name, "role": role,
                "vmid": vm_id_for(ident, idx[name]),
                "windows": is_windows_template(boxes[idx[name]].get("template") or ""),
                "alpine": "alpine" in (boxes[idx[name]].get("template") or "").lower(),
                # Satellite teams' VMs live on satellite hosts; the guest-agent channel is
                # node-scoped, so a Windows probe on the engine's node always fails.
                "node": box_nodes.get((team_key, name)) or default_node,
            })

    def _probe(job):
    # Returns an outcome instead of printing; the main thread aggregates in serial order.
        team_key, name = job["team_key"], job["name"]
        ident, domain = job["ident"], job["domain"]
        # real comps always carry last_octet; the older verify fixtures do not
        ip = (box_ips.get((team_key, name))
              or f"192.168.{ident}.{boxes[idx[name]].get('last_octet', 0)}")
        box_user = (ctx or {}).get("box_username") or BOX_USERNAME_DEFAULT
        gcp = platform == "gcp"

        def _ssh(cmd, timeout=120):
            return context.ssh_via_gateway(
                ctx or {"ssh_key_path": str(context.resolve_ssh_key())}, ip, cmd,
                timeout=timeout, user=box_user)

        if job["windows"]:
            # gcp has no PVE guest agent: the deploy key over sshd is the box's channel.
            if gcp:
                try:
                    r = ssh_windows(ctx, ip, win_ps, user=box_user, timeout=120)
                    return {"kv": _kv(r.stdout), "err": r.stderr or "", "info": [],
                            "fail": ""}
                except Exception as e:
                    return {"kv": None, "err": "", "info": [],
                            "fail": f"  FAIL  {team_key}/{name}: ssh probe failed "
                                    f"({str(e)[:80]})"}
            try:
                _rc, out, err = guest_agent_exec_windows(job["node"], job["vmid"],
                                                         win_ps,
                                                         timeout=120)
                return {"kv": _kv(out), "err": err or "", "info": [], "fail": ""}
            except Exception as e:
                return {"kv": None, "err": "", "info": [],
                        "fail": f"  FAIL  {team_key}/{name}: guest-agent probe failed "
                                f"({str(e)[:80]})"}
        if job["alpine"]:
            # Alpine is joined through Samba (no realmd/sssd in the stable repos).
            realm_cmd = ("echo HOST=$(hostname -s); "
                         "if [ \"$(id -u)\" -eq 0 ]; then net ads testjoin >/dev/null 2>&1; "
                         "else sudo -n net ads testjoin >/dev/null 2>&1; fi "
                         "&& echo JOINED=1 || echo JOINED=0")
        else:
            realm_cmd = (f"echo HOST=$(hostname -s); "
                         f"realm list 2>/dev/null | grep -qi "
                         f"{shlex.quote(f'domain-name: *{domain}')} "
                         f"&& echo JOINED=1 || echo JOINED=0")
        if gcp:
            try:
                kv = _kv(_ssh(realm_cmd, timeout=60).stdout)
                if kv.get("JOINED") is None:
                    raise CheckError("unparseable realm probe")
                return {"kv": kv, "err": "", "info": [], "fail": ""}
            except Exception as e:
                return {"kv": None, "err": "", "info": [],
                        "fail": f"  FAIL  {team_key}/{name}: ssh probe failed "
                                f"({str(e)[:80]})"}
        try:
            _rc, out, err = guest_agent_exec_root(job["node"], job["vmid"], realm_cmd,
                                                  timeout=60)
            return {"kv": _kv(out), "err": err or "", "info": [], "fail": ""}
        except Exception as agent_err:
            # The PVE agent channel has a per-instance exec breaker that can stay tripped; Linux
            # boxes are still reachable over gateway SSH — fall back before failing the gate.
            try:
                kv = _kv(_ssh(realm_cmd, timeout=60).stdout)
                if kv.get("JOINED") is None:
                    raise CheckError(f"unparseable realm probe: {kv}")
                return {"kv": kv, "err": "",
                        "info": [f"  INFO  {team_key}/{name}: agent channel unavailable, "
                                 f"probed over gateway SSH"],
                        "fail": ""}
            except Exception as ssh_err:
                return {"kv": None, "err": "", "info": [],
                        "fail": f"  FAIL  {team_key}/{name}: guest-agent probe failed "
                                f"({str(agent_err)[:80]}) and gateway-SSH fallback failed "
                                f"({str(ssh_err)[:60]})"}

    probe_results = run_concurrent(jobs, _probe, max_workers=MAX_CONCURRENCY)

    # DC-side trust map: a member can self-report joined while the DC's re-promoted AD holds NO
    # machine account for it; the member-side probe cannot see that.
    pcs_by_team = {}
    for job, outcome in zip(jobs, probe_results):
        kv = outcome.get("kv") if isinstance(outcome, dict) else None
        if kv and job["role"] == "dc" and kv.get("PCS") is not None:
            pcs_by_team[job["team_key"]] = {
                n.strip().upper() for n in kv["PCS"].split(",") if n.strip()}

    for job, outcome in zip(jobs, probe_results):
        team_key, name, role = job["team_key"], job["name"], job["role"]
        domain, windows = job["domain"], job["windows"]
        if isinstance(outcome, Exception):
            raise outcome
        for line in outcome["info"]:
            print(line)
        if outcome["fail"]:
            print(outcome["fail"])
            ok = False
            continue
        kv, err = outcome["kv"], outcome["err"]
        if role == "dc":
            if kv.get("ADERR") or kv.get("DNSROOT", "").lower() != domain:
                print(f"  FAIL  {team_key}/{name}: DC not serving {domain} "
                      f"({kv.get('ADERR') or kv.get('DNSROOT') or (err or '').strip()[:80]})")
                ok = False
                continue
            dsid = kv.get("DSID") or ""
            if not _valid_domain_sid(dsid):
                print(f"  FAIL  {team_key}/{name}: {domain} reports no valid "
                      f"DomainSID ({dsid or 'DSID missing'} — a promoted DC must "
                      f"answer Get-ADDomain with an S-1-5-21-* SID)")
                ok = False
                continue
            domain_sids.setdefault(dsid, []).append(team_key)
            svc = kv.get("SVC", "").lower() == "true"
            print(f"  {'PASS' if svc else 'FAIL'}  {team_key}/{name}: {domain} "
                  f"DomainSID {dsid}; {acct_label} {'present' if svc else 'MISSING'}")
            ok &= svc
        elif windows:
            joined = kv.get("PARTOF", "").lower() == "true" and kv.get("DOMAIN", "").lower() == domain
            trusted = _member_trusted(job, kv, pcs_by_team)
            verdict = "joined" if joined else "NOT joined"
            detail = ""
            if trusted is False:
                verdict += "; DC has NO machine account for it"
                detail = " — dead trust (the DC was re-promoted; the member self-report is stale)"
            elif trusted is True and joined:
                detail = "; machine account confirmed on the DC"
            print(f"  {'PASS' if joined and trusted is not False else 'FAIL'}  "
                  f"{team_key}/{name}: {verdict} to {domain}{detail}")
            ok &= joined and trusted is not False
            machine_sids.setdefault(kv.get("MSID"), []).append(f"{team_key}/{name}")
        else:
            joined = kv.get("JOINED") == "1"
            trusted = _member_trusted(job, kv, pcs_by_team)
            label = "domain-joined" if job["alpine"] else "realm-joined"
            verdict = label if joined else f"NOT {label}"
            if trusted is False:
                verdict += "; DC has NO machine account for it"
            print(f"  {'PASS' if joined and trusted is not False else 'FAIL'}  "
                  f"{team_key}/{name}: {verdict} to {domain}")
            ok &= joined and trusted is not False
    dupes = {sid: t for sid, t in domain_sids.items() if len(t) > 1}
    if dupes:
        for sid, t in dupes.items():
            print(f"  FAIL  DomainSID {sid} shared by {', '.join(t)} — DC promotion reused "
                  f"image state (the DC box type must use an unbooted golden)")
        ok = False
    elif domain_sids and dc_name:
        if len(teams) > 1:
            print(f"  PASS  {len(domain_sids)} team domain(s), all DomainSIDs unique")
        else:
            print("  PASS  1 team domain, DomainSID well-formed "
                  "(uniqueness needs a second team to exercise)")
    shared = {sid: v for sid, v in machine_sids.items() if len(v) > 1}
    for sid, v in shared.items():
        print(f"  INFO  member machine SID {sid} shared by {', '.join(v)} "
              f"(linked clones of one golden — harmless for isolated forests)")
    if not ok:
        return gate_fail("domains", "domain validation failures above")
    return gate_pass("domains", f"{len(domain_sids)} team domain(s) validated")
