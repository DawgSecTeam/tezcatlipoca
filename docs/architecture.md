# Architecture

> Normative invariants and architectural boundaries live in root [`../architecture.md`](../architecture.md).

`create-competition.py` (→ `deploy.py` → `deploy_lib/`) builds a per-competition scoring range in
eight phases: generate Quotient config and a nakon machine list, provision the target platform through
`providers/{proxmox,gcp}` (routing Proxmox work to `estate/` + `infra/` and Compute Engine work to
`providers/gcp/`), bootstrap the scoring engine, and plant services and misconfigurations with nakon.
Quotient scores; nakon provisions. The engine is the only host with a NIC on every team network: SSH
jump host, nakon execution host, NAT gateway. Team isolation is iptables on the engine (doubled by
cross-subnet deny on GCP). Red is a range component like the engine and the team boxes: tlaloc is the
red engine, provisioned by `red/` in phase 7 and torn down with the range.

There is one pipeline version. The deploy refuses a state document written by a different
`pipeline_version`; teardown and redeploy both refuse a document without a `run_id`
(`redeploy/redeploy_gate_ops.py` reads it through `estate.state.read_flat`, the same reader every
other tool uses).

## Platform providers

A range deploys onto ONE platform — `proxmox` or `gcp` — picked per run (`--platform`, or the
queue's `platform` param, recorded in `identity.platform`; a document without the field is a
pre-split proxmox range). The phase modules own ordering, printing and the through-the-engine
SSH work; every estate-touching step dispatches through `providers.of_ctx(ctx)`, so the request
side never picks an implementation the driver did not record. The platform concept map:

| Pipeline noun | Proxmox | GCP |
|---|---|---|
| team networks | `vmbr<id>` bridges, comment ownership | one VPC per run (name = `tz-<comp>-<run8>`), a subnet per team; `.1` is the VPC gateway and the engine holds `.2` (team box `last_octet` shifts `+1` on GCP across `common/targets.py` and `quotient/setup.py`) |
| isolation / NAT | engine iptables on `FORWARD`/`POSTROUTING` | the same engine iptables (GCP's implied cross-subnet deny doubles it); egress via Cloud NAT |
| ownership | PVE tags + clone marker; MARKER verdict for interrupted clones | labels `tz-comp`/`tz-run`/`tz-role`/`tz-unit` on every instance and image; creates are atomic, so the marker class has no analog |
| engine mgmt address | static `10.0.0.x` on the flat L2 | the engine's ephemeral public IP, firewalled to `gcp.ingress_sources` (SSH + scoreboard) |
| templates | full clone → `qm template`, hash on the description | custom images from the stopped build VM, hash on a label (`tezcatlipoca-m4`) |
| team boxes | linked clones of the golden | instances booting the golden image with a pinned `networkIP` per NIC |
| restore points | disk-only `qm snapshot` (`tz-base`/`tz-ready`) | machine images of the stopped instance (taking one reboots the box; the restored state is disk-equivalent) |
| pre-network exec | QEMU guest agent (`guest_exec`) | none — identity and first-boot config ride instance metadata (cloud-init on the GCE datasource) |
| base images | `proxmox.template_vm_id` + `template` tag | `[gcp.image_map]`: boxes.json template name → stock family (newest non-deprecated) or a pinned build |
| preflight | vmid/bridge/headroom/`run_preflight` | `providers/gcp/preflight`: platform matrix, image-map resolution, leftover label sweep, NIC ceiling, quotas, headscale |
| teardown | `estate/destroy.py` tiers + sweeps | `providers/gcp` destroy tiers (instances → images → machine images → the VPC last, after its subnets empty) |

The vmid stays the pipeline's positional unit identity on both platforms (frozen roster, reorder
refusal); on gcp it rides the generator's NAME and the `tz-unit` label, which is what resume-guard
and teardown probes read. GCP's per-run VPCs never route to each other, so concurrent ranges may
reuse identical team CIDRs.

Per-symbol rationale: [internals.md](internals.md). Open problems: [known-issues.md](known-issues.md).

## Layout

| Path | Purpose |
|---|---|
| `*-competition.py`, `competition-ops.py`, `portal-access.py`, `test-artifacts.py`, `compile-packet.py`, `sync-template.py`, `generate-packet.py`, `run-schedule.py` | Thin CLIs. Hyphenated, so not importable; `pipeline_api.py` is the import surface for `redeploy-competition.py` |
| `deploy_lib/` | Deploy pipeline: `cli`, `runner` (`deploy()`), `prepare`, `context`, `placement`, `estate_inputs`, `golden_plan`, …; `phases/` holds the eight phase functions |
| `providers/` | The platform layer between the pipeline and estate mutation: `providers/proxmox` dispatches to `estate/` + `infra/`, `providers/gcp` is the Compute Engine backend (one VPC per run, label ownership, goldens as hash-stamped custom images, machine-image restore points). One range runs on ONE platform, recorded in `identity.platform` |
| `infra/` | Proxmox transport, ownership, lifecycle, console tokens, and preflight (`client`, `guest_exec`, `ownership`, `lifecycle`, `console`, `gates`, `collisions`, `resources`, `reservations`) |
| `nakonops/` | Nakon surface: config generation, pin validation, bundle build, engine flock, `run_nakon` |
| `golden/` | Golden set: build, plant, convert to template, slot arithmetic, disk sizing |
| `engine/` | Engine template lifecycle (hash, freeze, build) and engine bootstrap/identity/health/event steps |
| `guests/` | Per-box hardening, service fixups, AD forests (`domain_ops`), Alpine/Ubuntu/apt shims |
| `multinode/`, `net/` | Placement, satellite jump VMs, template sync, in-path pfSense/VyOS firewalls, Headscale remote access |
| `redeploy/`, `teardown/`, `verifier/`, `prepared/` | Redeploy modes, teardown engine, post-deploy gate package, prepared-point fingerprinting |
| `portal/`, `artifacts_lib/`, `packet_ops/`, `blue-kit/` | Browser console portal (`portal/`), run evidence collection/archiving (`artifacts_lib/`), packet compiler (`packet_ops/`), blue helper scripts (`blue-kit/`) |
| `quotient/` | `setup.py` (`event.conf`, team seeding, unpause, injects; `_SERVICE_TO_CHECK`) and `lifecycle_ops.py` (`start`/`freeze`/`resume`/`end`) |
| `common/` | `constants` (vmid math, limits, snapshot names), `targets`, `ssh_ops`, `windows_ops`, `timing`, `utils`, `comp_paths` |
| `estate/` | State document (`state`, `schema_version = 2`), native process config (`config`), Proxmox creators (`apply`), guest-side engine setup (`engine_setup`), and tier teardown (`destroy`) |
| `red/`, `scrim/`, `scrim_report/`, `run-agent-scrim.py`, `scrim-report.py` | Red-team range ops (`red01_ops`, `tlaloc_ops`, `sliver_ops`, `c3rberus_ops`, legacy `gaia_ops`) and the red/blue scrim harness ([scrim-harness.md](scrim-harness.md)) |
| `tlaloc/` | The red agent as a self-contained folder: package, tests, docs, systemd unit. Staged to red01 at `/opt/tlaloc` by `red/tlaloc_ops.py` and run by `tlaloc.service` |
| `vendor/nakon` | Local gitignored install (`vendor/nakon/.env` holds vulndb credentials); CLI-only catalog access and bundle builder |

## Phases

`--from-phase N` needs state from the same pipeline version, and is refused if the state never saw
the earlier phases complete (`--force-from-phase` overrides).

1. **Reclaim + local reset** — a deploy destroys nothing a run owns. A leftover range (team boxes,
   engine, jump VMs, bridges) is a preflight *refusal* naming `destroy-competition.py`; this
   competition's own templates are kept and adopted (phase 2/4 reuse them by hash, rebuilding only on
   drift). Phase 1 itself reclaims the untagged interrupted clones carrying this competition's clone
   marker, resets `.nakon-domain-*` / `.postclone-swept`, and clears the previous teardown's journal.
   Skipped when `--from-phase > 1`.
2. **Engine template + engine create** — compute the engine template hash (base image vmid, pinned
   `quotient_ref`, the `bootstrap_scoring_engine` + clean-step code, normalized so comments are not
   drift); reuse on match,
   rebuild on drift (never when frozen: config drift fails, code drift warns). Rebuild = full-clone
   base, bootstrap, clean (containers, volumes, `.env`, host keys, machine-id, cloud-init),
   `qm template`. Then `estate.apply.create_bridge` builds each team bridge and `create_engine` clones
   the engine from the template with one NIC per bridge, in NIC order; `estate.engine_setup.cold_boot`
   hard-stops and starts it (a guest reboot would not surface the new VirtIO NICs) and
   `configure_engine_network` addresses them over SSH. Multi-node: per-satellite jump VMs (pool of 4),
   then `routing_ops` gates engine→jump reachability.
3. **Prepare engine** — write `.env` before `compose up` (fresh Postgres volume, empty scoring DB every
   run), push `event.conf`/`linux.credlist`, re-assert NAT.
4. **Golden set + team-box clone** — full-clone one VM per box type onto the anchor team's subnet at
   `.240+`, plant the golden stage (strict, under the `tz-base` rollback guard), clean cloud-init,
   `qm template` (hash on the template description and in the state document). Then
   `estate.apply.create_team_boxes` clones every team box from its golden (an unmanaged box from its
   own template). Windows bootstrap, SSH/cloud-init waits, `setup_ubuntu_auth`, DNS fix, apt prep,
   `tz-base` snapshots. Records the plant-coverage verdict (`{box}-golden`, or `{box}-golden-slot{N}`)
   in the state document.
5. **Firewall bootstrap** — only when the lineup has an `unmanaged` + `in_path` box. Generate one
   pfSense `config-team<id>.xml` per team from `pfsense/pfsense-config-orig.xml`, push over SSH via
   the engine (clones boot as 192.168.1.1), wait for SSH on the WAN address, then cut the engine
   over: drop `192.168.<id>.1`, add `192.168.<id>.0/24 via 172.31.<id>.2`. A gate proves every team
   subnet routes through its firewall. The cutover is idempotent, so a `--from-phase 5` resume re-pushes
   every config and rewrites the netplan in place.
6. **Pre-domain pass** — plant the pre-domain stage (sshd/sudoers touchers) on every team box
   (lenient, `--jobs`), then `fix_services_on_boxes` on Linux boxes only. Failures are recorded per
   machine. `.postclone-swept` lets a resume skip it.
7. **Domains → final pass → service fixups → red staging → account-file modes → trail wipe** —
   per-team AD forests concurrently (serial within a team), then the final stage (disruptive DNS/apt
   and boot-hostile configs) after the joins, then `fix_services_on_boxes` so credlist `useradd`
   runs BEFORE account-file mode pins. Then red is **staged, not deployed**
   (`tlaloc_ops.plant_assume_breach(deploy_implants_now=False)`: red01, its C2 and the whole frozen
   payload matrix, every step fatal) — the decide point is [Snapshots](#snapshots): the restore
   point must be a range nobody has compromised. Then the `.nakon-late.json` pass for account-file
   mode pins (`constants.ACCOUNT_FILE_MODE_CONFIGS`), and the trail wipe. A Compfile that still says
   `team_beacons` is refused. The firewall's `tz-base` lands at the end of phase 5, after cutover.
8. **Prepared point → arm → start** — poll Quotient, re-ensure MySQL credlist users, `seed_teams`
   with `start=False` (clock held), deploy the optional student portal (`portal 1`,
   [portal.md](portal.md)), then take one `tz-ready` restore point per VM class at the same moment
   (boxes, red01, engine) and record `.prepared-fingerprint.json`. Then either `--hold-start` leaves
   the range prepared for `competition-ops.py start`, or the deploy **arms** red
   (`begin_red_after_delivery`: day-0 seed, C2-channel proof, trail wipe, red loop), starts the
   competition clock and unpauses scoring (`unpause_engine`), and creates injects anchored to T0.

## Data flow

```
Compfile + boxes.json
  → box_services.json / box_vulns.json   (randomized via nakon, or pinned; per box type)
  → nakon-config.json                    (per machine: ip/user/password/configurations)
  → generate_stage_configs:
      .nakon-golden.json     one machine per box type, golden stage     pass 1, strict, phase 4
      .nakon-predomain.json  every team machine, sshd/sudoers touchers  pass 2, lenient, phase 6
      .nakon-final.json      every team machine, disruptive/boot-hostile pass 3, lenient, phase 7
      .nakon-late.json       every team machine, account-file mode pins  pass 4, lenient, phase 7
      .nakon-postclone.json  pre-domain ∪ final; replayed by redeploy rollback/reconfigure
                             (the last pass is replayed separately, after redeploy's hardening)
  → content-addressed bundles (vendor/nakon/bundles/)
  → engine /opt/nakon/<run-tag>/  (`nakon deploy --bundle --config [--only] [--strict] [--jobs N]` over SSH)
```

- `Compfile` (`name`/`scenario`/`difficulty`) and `boxes.json` (`name`/`template`/`cpu`/`memory_mb`/`disk_gb`/`last_octet`) are the only required inputs; `users.json` and `domain_roles.json` are optional.
- `box_services.json`/`box_vulns.json` are per box type, so every team defends the identical set and Quotient wildcard checks (`192.168._.<octet>`) hold.
- Stage split: linked clones inherit the golden disk, so identity-free, non-disruptive configs plant once per box type. The rest splits by ordering: **pre-domain** must precede the domain pass (member joins authenticate over SSH, which a clone's fresh cloud-init can disturb); **final** must follow it (joins reboot members and need working DNS/apt); **last** holds account-file mode pins, which must follow every account writer of the deploy (`fix_services_on_boxes`' credlist `useradd` in phase 6 — shadow-utils recreates those files at their default modes), and phase 7 orders the last pass after the final stage and the red seed. Membership: `constants.PREDOMAIN_STAGE_CONFIGS` / `FINAL_STAGE_CONFIGS` / `ACCOUNT_FILE_MODE_CONFIGS`; `POST_CLONE_CONFIGS` is the union.
- Bundles are built operator-side; the engine never sees vulndb credentials. `--only` scopes a deploy without changing bundle content.

## Targets

`targets.enumerate_targets(teams, boxes)` yields one entry per `(team, box)`:

- `vmid = 200 + identifier*10 + box_index`; `common.targets.vm_id_for` is the sole derivation, frozen into the document's `roster` section at deploy (`persist_targets`).
- `ip = 192.168.<identifier>.<last_octet>`; `vm_name` is `team1-<box>` or `<identifier>-<box>`; nakon machine name is `<box>-team<identifier>`.
- Limits: `MAX_BOXES_PER_TEAM=10`, `MAX_TEAMS=154` (identifiers 101–254).

Enumerate from the full lists, then filter. vmid is positional; re-enumerating a filtered list assigns wrong IDs.

## Windows

Linux boxes use cloud-init (user, key, password, DNS 8.8.8.8, IP). Windows boxes skip it
(`common.windows_ops.is_windows_template` — the single `"win" in name.lower()` rule the classifiers
import; `estate.apply.create_team_box` applies the same test).

- `bootstrap_windows_box` (guest agent, base64 PowerShell) sets static IP/gateway/DNS, the `Administrator` password, and enables `sshd` and QEMU-GA with a port-22 rule. It is the only channel before networking and credentials exist.
- Templates are sysprepped (`/generalize /oobe /shutdown`, `<ComputerName>*</ComputerName>`) for a fresh hostname/SID per clone.

Domains (`domain_roles.json`, `{"dc01":"dc","member01":"member"}`), per team:

1. Promote the first `dc` box to forest `team<identifier>.local` (`ADDS`, `dsrm_password = box_password`). DC box types use an unbooted golden so each clone specializes its own SID.
2. Wait for guest agent, `sshd`, AD Web Services, then DNS SRV (`_ldap._tcp.dc._msdcs.<domain>`).
3. Join members: Windows via `Add-Computer` after repointing DNS; Debian/Ubuntu and Fedora via nakon `domain-join` (realmd/sssd); Alpine via `apk` + Samba's `net ads join` (the stable Alpine repositories have no realmd/adcli/sssd). Membership is probed (`Win32_ComputerSystem.PartOfDomain`, `realm list`, or `net ads testjoin` on Alpine); transient failures retry 3×.

Each rebooting step is its own single-machine nakon pass. A missing `domain_roles.json` skips domains; an invalid one (unparseable, role outside `dc`/`member`, or box not in `boxes.json`) is an error in `golden_target_ops.unbooted_golden_boxes` and `verifier.domains.check_domains`.

## Network and isolation

- Team bridges `vmbr<identifier>` have no physical ports. The engine has a virtio NIC per bridge plus `vmbr0`; team NICs are configured via `/etc/netplan/60-team-ifaces.yaml` (`192.168.<id>.1/24`) after a cold boot so new NICs enumerate, and each stanza is pinned by the NIC's MAC (`match: macaddress`) — positional `ens<N>` names hold only up to `net13`.
- Engine iptables: `FORWARD -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP` (inserted at line 1); `POSTROUTING -s 192.168.0.0/16 ! -d 192.168.0.0/16 -j MASQUERADE`.
- Docker wipes `FORWARD` on every restart, so `bootstrap_scoring_engine` installs `range-firewall.{sh,service,timer}` (after `docker.service`; 30 s) to re-assert both rules, and `range-healthcheck.{sh,service,timer}` (60 s, offset from :00/:30) logging to `/var/log/range-healthcheck.log`. `ensure_nat_forwarding` re-asserts at phase 3 and on redeploy.

Red is a range component owned by this tree; there is no sibling checkout and no second engine
([internals.md](internals.md#red-and-tlaloc)). `red/red01_ops.py` provisions red01: a linked clone of
the node's configured Ubuntu base template (`proxmox.template_vm_id`, resolved by name at
deploy; per-node template names live in `infrastructure-status.md`) on the run's reserved vmid/IP, with `net0` on the
management bridge, `net1` on the run's **private per-run bridge** `vmbrR<run hex>`
(`red_bridge_name(run_id)`), cloud-init user/key, `onboot`, and the run's ownership tags. Netplan
pins the network (`cloud-init` networking is disabled): the management address on the first NIC,
`10.200.0.10/24` on the second (`RED_SEGMENT_IP`), and `192.168.0.0/16 via 10.200.0.1`
(`RED_SEGMENT_GW`). The engine also gets a NIC on that bridge (last in its NIC order) holding
`10.200.0.1`; the private L2 is what keeps those two fixed addresses unique across concurrent
ranges.

`red01_ops.install_engine_rules` installs the engine's red rules: `range-red-firewall.service` +
`.timer` (30 s re-assert), separate from `range-firewall.*` because Docker wipes iptables on a
container restart. The segment rules are not optional — they are installed even when `red.c2 off`.
The script is a routed-segment FORWARD trio (`red → 192.168.0.0/16` ACCEPT, return
`RELATED,ESTABLISHED` ACCEPT, DROP toward red) plus, when the C2 supplies a callback port, a
per-team-gateway DNAT of each C2 transport port to `10.200.0.10:<server-port>` and a nat-ACCEPT
that keeps the flow out of the range's team SNAT. Sliver is the default C2 (`red.c2_engine sliver`,
installed by `red/sliver_ops.py`); `red.c2 off` skips the C2 install and the payload freeze, and of
the engine rules only the DNAT is skipped. Mythic remains selectable with `red.c2_engine mythic`. Satellite teams are reached through their jump: the jump
carries the single `RED_SEGMENT_SUBNET` path, accepts red to its local teams and SNATs it to
`192.168.<id>.1` (so red's source identity survives only on engine-node teams)
([multi-node.md](multi-node.md#routed-red)).
Attacks keep the red source end-to-end; scoring still sources from the team gateway.
`verify-competition.py --red-identity --red-teams all` proves the source survives and every team is
reachable.

## Snapshots

| Snapshot | When | Scope |
|---|---|---|
| `tz-base` | After boot/auth/DNS/apt prep, before plant (golden boxes) or before the post-clone sweep (team boxes) | Per VM |
| `tz-ready` | Phase 8, after every box-touching prep step: one moment for boxes, red01 and the engine | Per VM |

`tz-ready` is the **prepared** point, and it is deliberately uncompromised: boxes are built,
hardened and planted but carry no implant, red01 holds the C2 and its frozen payload matrix with
no `/var/lib/tlaloc` state, and the engine holds event.conf, the credlist and the seeded teams with
the clock stopped and no inject. Arming the range — the day-0 seed and the red loop — happens after
the snapshot, so a round can reset everything and re-arm. `redeploy-competition.py --mode prepared`
does that whole-range reset; `competition-ops.py start` re-arms it.

Disk-only (`vmstate 0`, fsfreeze via guest agent); constants `SNAP_BASE`/`SNAP_READY`. The golden `tz-base` guards a failed golden plant (pre-conversion only; templates cannot roll back). Needs ZFS, LVM-thin, Ceph, or qcow2 on file storage; thick LVM falls back to `reconfigure`/`rebuild`. Redeploy modes: [usage-agents.md](usage-agents.md#redeploy-modes).

## Nakon contract

Nakon is consumed as a CLI with `cwd = vendor/nakon` (reads `vendor/nakon/.env`). No `import nakon`, no direct MySQL, no vulndb-cli. Catalog access is build-time only; bundles carry no credentials.

- `nakon randomize --platform <linux|windows> --services N --vulns N --exclude <slow> --source auto --json` → `{services, vulns}`. Budgets: `ceil(difficulty/3)` services, `difficulty` vulns, excluding `splunk`/`roundcube`.
- `nakon build --config <abs> --out bundles --json` → `{bundle_id, path, plans, machines}`; content-addressed, shared across competitions; operator-side builds serialize on a lock.
- `nakon deploy --bundle … --config … [--only] [--strict] [--jobs N]` runs on the engine after `scp` to a per-run `/tmp/nakon-<tag>` → `/opt/nakon/<tag>/`. `--jobs` parallelizes across machines; per-machine step order is preserved. Staging dirs are removed only by the run that created them. The engine must already have paramiko (`python3-paramiko`, baked into the engine template) — the deploy probes and refuses by name rather than installing into the engine's python.

`vendor/nakon` is pinned to a release tag. Bump with `cd vendor/nakon && git checkout vX.Y.Z` and commit the pointer; develop nakon in its own repo.

## Secrets and state

Per-run secrets are generated in `deploy()` and written to `competitions/<id>/credentials.txt`
(0600) and the competition's state document `estate-state.json` (0600, atomic via the shared
`write_text_atomic`; the document is the authoritative source of the box passwords, and `credentials.txt`/`teams.json` are generated handoffs):

- `box_password` — `box_username` login on every box.
- `box_creds` — `admin`/`user1`/`user2`; must match `linux.credlist` on the engine.
- `admin`/`inject`/`postgres`/`redis` — Quotient and internal DB logins, written consistently to `/opt/quotient/.env`.

`estate/config.py` resolves the deploy's process config from `tezcatlipoca.toml` with `TEZ_*` env
overrides — the env name for a key is `TEZ_` + the key upper-cased with dots as underscores, the
`knobs.` prefix dropped (`knobs.thin_headroom` → `TEZ_THIN_HEADROOM`, `headscale.key_ttl` →
`TEZ_HEADSCALE_KEY_TTL`); env beats the file, and an in-process `config.activate()` override
(multi-node placement activation) beats both. The entrypoints load `.env` from the working
directory as a plain dotenv layer carrying those same names, so run them from the repo/worktree
root. Neither file is ever rewritten. `_SPEC` in `estate/config.py` is the
operator-facing key set; dashboard/portal handoff env vars (`TEZ_PAUSE_FILE`, `TEZ_DASHBOARD_*`,
`TEZ_OPS_*`) are internal handoffs, not config ([internals.md](internals.md#estate)).
`vendor/nakon/.env` holds vulndb
credentials. Everything per-run is gitignored:
`estate-state.json`, `teams.json`, `event.conf`, `linux.credlist`, `credentials.txt`,
`nakon-config.json`, `.nakon-*.json`, `.deploy-timings.jsonl`, `.postclone-swept`, `logs/`,
`deploy-*.log`. `boxes.json`, `box_services.json`, `Compfile` are not secret.

| File | Owns | Key fields |
|---|---|---|
| `estate-state.json` | Everything the run records: identity, secrets, roster, template records and the frozen flag, the multi-node placement, the red01 identity, teardown progress, deploy bookkeeping, and the resource inventory | `schema_version = 2`; sections `identity`, `secrets`, `roster`, `templates`, `placement`, `run` (carries `red`), `external`, `teardown`, plus `resources`, `updated_at`; API and section map in [internals.md](internals.md#estate) |
| `teams.json` | Generated credentials handoff for the tools that read files rather than the document (verifier, scrim) | `{<team>: {identifier, password}}` |
| `credentials.txt` | The human-readable secret sheet | same secrets, for an operator |
| `.deploy_state.json` | Staged INPUT for `tlaloc`'s intel contract on red01 (the agent has no access to the state document) — three fields only, not a second copy of state | `box_password`, `box_creds`, `admin_password` |

`deployed_endpoint` + `scoring_vm_id` (the document's `run`/`identity` sections) are the stale-state
guard. Marker files: `.postclone-swept` (removed by phase 1 and phase 4, written only after a clean
sweep; `run-agent-scrim.py` skips it), `.nakon-domain-<team>-*.json` (AD chain progress),
`.nakon-golden-slot<N>.json`.

## Invariants

- `common.targets.vm_id_for` is the sole vmid derivation; the deploy freezes it into the document's `roster` section, and a reordered `boxes.json` refuses.
- A resume reuses the original per-run secrets; `infra.gates` refuses to resume without the state document.
- Teardown destroys the document's recorded inventory (`estate/destroy.py`); a full teardown that finds no recorded `golden`/`engine_template` resources still reclaims them by vmid math (`teardown_templates`). Templates are a per-competition cache that a later deploy re-stamps with its own run id, so a recorded template carrying another run's id is not this range's to destroy: both paths report it as kept and leave it, dropping the stale record so the range can retire instead of stranding. A recorded template with no run id is reclaimed under the competition's tag set.
- `config_ops.collect_teams` builds the roster keys `team1`..`teamN`, and `enumerate_targets` special-cases `team1` (its boxes carry the golden-anchor `team1-<box>` names); the pipeline assumes a team literally named `team1`.
- `event.conf` reaches the engine before nakon runs. Phase 8 sub-steps are flag-gated because `unpause_engine` is not idempotent.
- On fresh clones the NOPASSWD sudoers grant lands before the DNS fix.
- The golden plant is the only strict pass and `qm template` is the checkpoint. A non-green plant must not convert; a partially converted set has no resume (destroy and redeploy). Clones inherit golden mistakes.
- A deploy never tears down a range: a leftover team box/engine/bridge is a preflight refusal and `destroy-competition.py` reclaims it. Linked clones still die before their golden templates — `estate/destroy.py`'s `TIERS` (team boxes and jumps, goldens, engine, engine template, bridges) is the only thing that decides it, because a clone shares its golden's base volume.
- Red is required and fatal: `common.utils.stages_red` is always true, so every range gets the red bridge, the engine's red NIC and red01, and every red step that runs (red01, the C2 install, the payload freeze, staging, the config contract, the day-0 seed, the seed manifest) raises on failure — a deploy that cannot stand up red fails instead of continuing.
- Teardown captures red's verdict (`tlaloc report`, `/var/lib/tlaloc` and the manifest into `<comp>/red/`) before destroying red01, and destroys it through `destroy_vm_if_exists` with the run's full tag set.
- Golden sets are per-competition; tear them down when the run's goal is met. Teams-only teardown is a mid-run mode.
- Never point a competition's state document at another host or engine vmid: its recorded VMs are not there, so nothing here could own or reclaim them. `gates.check_stale_estate_state` refuses.
- The competitor packet omits `box_vulns.json` (it would spoil the exercise).
- Pinned `box_services.json`/`box_vulns.json` make reruns deterministic.
- `wait_for_*` helpers poll with timeouts; a phase aborts only when every target is unreachable (systemic), not when one box is slow.

## Timeouts and parameters

| Parameter | Value | Why |
|---|---|---|
| Estate create parallelism | 1 (serial) | Concurrent full clones saturate datastore/API (HTTP 596, pvestatd hangs); `create_team_boxes` clones one target at a time |
| Proxmox task wait | 1800 s | Slow storage |
| Engine `compose up` | 600 s | Postgres initdb cold start |
| ADDS promotion | 20 min | |
| Teardown sweep workers | 4 | Deletes are metadata-light; bulk clone writes stay serial |
| Golden per-box pools, jump-VM builds, snapshot pools | 4 | Per-box Proxmox work bound |
| verify probe pools, per-box wait pool | 8 | SSH/agent probes, ≤ sshd `MaxSessions` 64 |

## Security

- All passwords are generated per competition; the repo is public, so fixed literals are guessable.
- The resource inventory records identifiers, tags and vmids only; passwords live in the document's `secrets` section (0600).
