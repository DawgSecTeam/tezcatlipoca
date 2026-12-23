# Environment facts — hosts, templates, vmids

Pipeline/host behavior that holds on any node. **Estate-specific ground truth — which hosts exist, their endpoints and node names, datastores, template vmids, token locations, and what is live right now — lives in `infrastructure-status.md` at the repo root (gitignored, local only).** Read it before touching a host; it wins over anything here or in tracked docs.

## Hosts

The estate has more than one Proxmox host on different endpoints, API tokens and datastores; they are not interchangeable, and at least one is routinely shared with non-range VMs (per-host details: `infrastructure-status.md`). **Ping is not a liveness signal**: probe `curl -k https://<node>:8006/` for any HTTP code, not `000`. State, snapshots and disks survive a node outage; resume with `--from-phase`.

## Templates

Cloud-init capability is what makes a template usable; which vmid carries which base image is `infrastructure-status.md`, the build procedure is [usage-people.md](usage-people.md#templates).

- **Fedora + the guest agent is confined** (SELinux `virt_qemu_ga_t`): golden builds set `SELINUX=permissive` on Fedora goldens before sealing; verify `getenforce` on a clone after any template rebuild.
- **Alpine** ships without `ssh_pwauth` and without a `%wheel` sudoers rule in the main file — a NOPASSWD entry living only in `sudoers.d` vanishes if a `writable-sudoers` plant makes that dir 0777.
- **Alpine AD join uses Samba, not realmd/sssd**: its stable repositories have no `realmd`/`adcli`/`sssd`; the engine installs `krb5 samba-common samba-common-tools samba-client` with `apk`, writes `krb5.conf`/`smb.conf`, and runs `net ads join`; membership is checked with `net ads testjoin`. The box needs working DNS and outbound `apk` access. This is a machine trust only — no sssd/PAM domain login. The `domain-join` catalog config does not handle Alpine.
- **Windows** ships all firewall profiles disabled, so firewall-rule effects do nothing until `Set-NetFirewallProfile -All -Enabled True` (`common/windows_ops.py` does this). A Windows clone's guest agent takes minutes to appear.
- **red01 is cloned from the node's configured Ubuntu base template** — the template named by `proxmox.template_vm_id` is resolved by name at deploy (`red/red01_ops._estate_ubuntu_template`), with `DEFAULT_TEMPLATE` (`base-ubuntu24.04-fix`) only as fallback; there is no per-competition red template.

## vmid occupancy

- **Default team identifiers (101+) collide on shared hosts.** Pass `TEZ_TEAM_IDENTIFIERS` (or `--team-identifiers`, or `--auto-block`) explicitly on any host that is not empty; occupied blocks per host: `infrastructure-status.md`.
- **red01's slot is reserved per competition, never a shared default**: vmid from Compfile `red01_vmid`, else the placement's recorded one, else derived one golden stride past this placement's last band (`red/red01_ops.default_red_vmid`); IP from Compfile `red01_ip`, else recorded, else selected at deploy from `infra/collisions.RED01_IP_BAND` (`10.0.0.240`–`.249`) — the lowest address nothing answers and this placement does not already claim. The vmid is preflight-gated (`infra/red01.py`): an occupied slot is a refusal naming the owner.
- **Engine management IPs are shared across concurrent deploys unless separated**: give each concurrent comp its own `TEZ_ENGINE_MGMT_IP`. A fresh deploy auto-selects the lowest free address in `ENGINE_MGMT_BAND` only when every running guest's agent answers; with any unverifiable guest it keeps the default and the preflight refuses, naming the guests. Band override: `engine.mgmt_ip_band`.
- **Reclaim orphaned ranges with `destroy-competition.py` from the matching comp dir**, never an ad-hoc sweep. Occupancy is not tracked in docs — check the Proxmox API on the target host before a deploy.

## Node runtime behavior

- **The management network is one flat L2 across hosts**: `TEZ_ENGINE_MGMT_IP` and the satellites' `jump_mgmt_ip` are contested cluster-wide, not per host.
- **netplan refuses world-readable configs** — the engine's team-NIC netplan files are mode `0600`.
- **Docker re-syncs iptables on every container start/restart** (`FORWARD` → DROP, team rules wiped); `range-firewall.timer`/`range-healthcheck.timer`, `range-red-firewall.timer` and `ensure_nat_forwarding` cover this ([architecture.md](architecture.md#network-and-isolation)).
- **Quotient crash-loops without `event.conf`**, so it's pushed before nakon runs.
- **New VirtIO NICs need a cold boot** — a guest-level reboot doesn't trigger the PCI scan.
- **Fresh clones can boot with an empty `/etc/resolv.conf`** (cloud-init ignores `dns.servers` on a static IP), so `fix_dns_on_boxes` runs in the deploy. Never point boxes at their own team's `dns*` box at clone time — deadlock (its bind9 needs a working resolver to install via apt).
- **Stale ifupdown2 state breaks `ifreload -a` node-wide**: `/run/network/ifstatenew` can carry dead bridges from gone comps. Repair: `rm /run/network/ifstatenew && ifreload -a`. Tear team bridges down with `ifdown`, never raw `ip link del`.

## Headscale

An external instance the pipeline administers over ssh+sudo (`TEZ_HEADSCALE_*`; host and credentials: `infrastructure-status.md`; [remote-access.md](remote-access.md)). The policy is regenerated by `net/remote_access_ops.py`; team grants key on untagged usernames because tag-sourced grants do not reach routers' packet filters.