# Architecture

> Normative invariants and architectural boundaries live in root [`../architecture.md`](../architecture.md) — including the ownership, isolation, and secret-hygiene rules this document's descriptions rely on. Per-symbol design rationale: [internals.md](internals.md). Open problems: [known-issues.md](known-issues.md).

`create-competition.py` (→ `deploy.py` → `deploy_lib/`) builds a per-competition scoring range in
eight phases: generate Quotient config and a nakon machine list, provision the target platform
through `providers/{proxmox,gcp}`, bootstrap the scoring engine, and plant services and
misconfigurations with nakon. Quotient scores; nakon provisions. The engine is the only host with a
NIC on every team network: SSH jump host, nakon execution host, NAT gateway. Team isolation is
iptables on the engine (doubled by cross-subnet deny on GCP). Red is a range component: tlaloc is
the red engine, provisioned by `red/` in phase 7 and torn down with the range.

There is one pipeline version. The deploy refuses a state document written by a different
`pipeline_version`; teardown and redeploy both refuse a document without a `run_id`.

## Platform providers

A range deploys onto ONE platform — `proxmox` or `gcp` — picked per run (`--platform`, recorded in
`identity.platform`; a document without the field is a pre-split proxmox range). Every estate-touching
step dispatches through `providers.of_ctx(ctx)`. The platform concept map:

| Pipeline noun | Proxmox | GCP |
|---|---|---|
| team networks | `vmbr<id>` bridges, comment ownership | one VPC per run (`tz-<comp>-<run8>`), a subnet per team; `.1` gateway, engine `.2` (box `last_octet` shifts `+1`) |
| isolation / NAT | engine iptables on `FORWARD`/`POSTROUTING` | same engine iptables (GCP's cross-subnet deny doubles it); egress via Cloud NAT |
| ownership | PVE tags + clone marker | labels `tz-comp`/`tz-run`/`tz-role`/`tz-unit` on every instance and image |
| engine mgmt address | static `10.0.0.x` on the flat L2 | ephemeral public IP, firewalled to `gcp.ingress_sources` |
| templates | full clone → `qm template`, hash on the description | custom images from the stopped build VM, hash on a label (`tezcatlipoca-m4`) |
| team boxes | linked clones of the golden | instances booting the golden image, pinned `networkIP` per NIC |
| base images | `proxmox.template_vm_id` + `template` tag | `[gcp.image_map]`: template name → stock family or pinned build |
| teardown | `estate/destroy.py` tiers + sweeps | `providers/gcp` tiers (instances → images → machine images → VPC last) |

The vmid stays the pipeline's positional unit identity on both platforms (frozen roster, reorder
refusal); on GCP it rides the generator's NAME and the `tz-unit` label. GCP's per-run VPCs never
route to each other, so concurrent ranges may reuse identical team CIDRs.

## Layout

| Path | Purpose |
|---|---|
| `*-competition.py`, `competition-ops.py`, `portal-access.py`, `test-artifacts.py`, `compile-packet.py`, `sync-template.py`, `generate-packet.py`, `run-schedule.py` | Thin CLIs (hyphenated, not importable); `pipeline_api.py` is the import surface |
| `deploy_lib/` | Deploy pipeline: `cli`, `runner` (`deploy()`), `prepare`, `context`, `placement`, `inputs`, `secrets`, `configs`, `golden_plan`, `failure`; `phases/` holds the eight phase functions |
| `providers/` | Platform layer: `providers/proxmox` dispatches to `estate/` + `infra/`; `providers/gcp` is the Compute Engine backend |
| `infra/` | Proxmox transport, ownership, lifecycle, console tokens, preflight (`client`, `guest_exec`, `ownership`, `lifecycle`, `console`, `gates`, `collisions`, `resources`, `reservations`, `red01`) |
| `nakonops/` | Nakon surface: config generation, pin validation, bundle build, engine flock, `run_nakon` |
| `golden/`, `engine/` | Golden set (build, plant, convert, slot arithmetic, disk sizing) + engine template lifecycle (hash, freeze, build) and engine bootstrap/health/event steps |
| `guests/` | Per-box hardening, service fixups, AD forests (`domain_ops`), Alpine/Ubuntu/apt shims |
| `multinode/`, `net/` | Placement, satellite jump VMs, template sync, in-path pfSense/VyOS firewalls, Headscale remote access |
| `redeploy/`, `teardown/`, `verifier/`, `prepared/` | Redeploy modes, teardown engine, post-deploy gate package, prepared-point fingerprinting |
| `portal/`, `artifacts_lib/`, `config/packet_ops.py`, `blue-kit/` | Console portal, run evidence collection/archiving, packet compiler, blue helper scripts |
| `quotient/` | `setup.py` (`event.conf`, team seeding, unpause, injects); `lifecycle_ops.py` (`start`/`freeze`/`resume`/`end`) |
| `common/` | `constants` (vmid math, limits, snapshot names), `targets`, `ssh_ops`, `windows_ops`, `timing`, `utils`, `comp_paths` |
| `estate/` | State document (`state`, schema v2), process config (`config`), Proxmox creators (`apply`), engine setup (`engine_setup`), tier teardown (`destroy`) |
| `red/`, `scrim/`, `scrim_report/`, `run-agent-scrim.py`, `scrim-report.py` | Red-team range ops (`red01_ops`, `tlaloc_ops`, `sliver_ops`, `c3rberus_ops`, legacy `gaia_ops`) and the scrim harness ([scrim-harness.md](scrim-harness.md)) |
| `tlaloc/` | The red agent as a self-contained folder (package, tests, docs, systemd unit), staged to red01 at `/opt/tlaloc` by `red/tlaloc_ops.py` |
| `vendor/nakon` | Local gitignored install (`.env` holds vulndb credentials); CLI-only catalog access and bundle builder |

## Phases

`--from-phase N` needs state from the same pipeline version and is refused if the state never saw
the earlier phases complete (`--force-from-phase` overrides). A deploy destroys nothing a run owns:
a leftover range is a preflight *refusal* naming `destroy-competition.py`.

1. **Reclaim + local reset** — reclaims untagged interrupted clones carrying this competition's
   clone marker; resets `.nakon-domain-*` / `.postclone-swept` and the previous teardown's journal.
   Skipped when `--from-phase > 1`.
2. **Engine template + engine create** — template hash: reuse on match, rebuild on drift (never
   when frozen). Build each team bridge, clone the engine with one NIC per bridge, `cold_boot`
   (a guest reboot would not surface new VirtIO NICs), address the NICs over SSH.
3. **Prepare engine** — `.env` before `compose up` (fresh Postgres volume, empty scoring DB every
   run), push `event.conf` and the per-box `<box>.credlist` files, re-assert NAT.
4. **Golden set + team-box clone** — full-clone one VM per box type onto the anchor team's subnet
   at `.240+`, plant the golden stage (strict, under the `tz-base` rollback guard), clean
   cloud-init, `qm template`. Clone every team box from its golden; Windows bootstrap, auth/DNS/apt
   prep, `tz-base` snapshots. Records the plant-coverage verdict in the state document.
5. **Firewall bootstrap** — only with an `unmanaged` + `in_path` box. Generate one firewall config
   per team, push over SSH via the engine, cut the engine over to route
   `192.168.<id>.0/24 via 172.31.<id>.2`. Idempotent: a `--from-phase 5` resume re-pushes.
6. **Pre-domain pass** — plant the pre-domain stage (sshd/sudoers touchers) on every team box
   (lenient, `--jobs`), then `fix_services_on_boxes` on Linux boxes only. `.postclone-swept` lets a
   resume skip it.
7. **Domains → final pass → service fixups → red staging → account-file modes → trail wipe** —
   per-team AD forests, then the final stage (disruptive/boot-hostile configs), then
   `fix_services_on_boxes` so credlist `useradd` runs BEFORE account-file mode pins. Red is
   **staged, not deployed** (`plant_assume_breach(deploy_implants_now=False)`) — the restore point
   must be a range nobody has compromised. Then the `.nakon-late.json` mode pass and the trail
   wipe. A Compfile that still says `team_beacons` is refused.
8. **Prepared point → arm → start** — poll Quotient, `seed_teams` with `start=False` (clock held),
   deploy the optional student portal, take one `tz-ready` restore point per VM class (boxes,
   red01, engine) at the same moment, record `.prepared-fingerprint.json`. Then either
   `--hold-start` leaves the range for `competition-ops.py start`, or the deploy arms red, starts
   the clock, unpauses scoring, and creates injects anchored to T0.

## Data flow

```
Compfile + boxes.json
  → box_services.json / box_vulns.json   (randomized via nakon, or pinned; per box type)
  → nakon-config.json                    (per machine: ip/user/password/configurations)
  → generate_stage_configs:
      .nakon-golden.json     one machine per box type, golden stage      phase 4, strict
      .nakon-predomain.json  every team machine, sshd/sudoers touchers   phase 6, lenient
      .nakon-final.json      every team machine, disruptive/boot-hostile phase 7, lenient
      .nakon-late.json       every team machine, account-file mode pins  phase 7, lenient
      .nakon-postclone.json  pre-domain ∪ final ∪ late; replayed by redeploy rollback/reconfigure
  → content-addressed bundles (vendor/nakon/bundles/)
  → engine /opt/nakon/<run-tag>/  (`nakon deploy --bundle --config [--only] [--strict] [--jobs N]` over SSH)
```

- Stage split: linked clones inherit the golden disk, so identity-free, non-disruptive configs plant once per box type. The rest splits by ordering: **pre-domain** before the domain pass (joins authenticate over SSH), **final** after it (joins reboot members and need working DNS/apt), **late** last (account-file mode pins must follow every account writer — credlist `useradd` recreates those files at default modes). Membership: `constants.PREDOMAIN_STAGE_CONFIGS` / `FINAL_STAGE_CONFIGS` / `ACCOUNT_FILE_MODE_CONFIGS`; `POST_CLONE_CONFIGS` is the union. Required inputs (`Compfile`, `boxes.json`; optional `users.json`, `domain_roles.json`): [usage-agents.md § pre-authoring](usage-agents.md#pre-authoring).
- Bundles are built operator-side; the engine never sees vulndb credentials.

## Targets

`targets.enumerate_targets(teams, boxes)` yields one entry per `(team, box)`:

- `vmid = 200 + identifier*10 + box_index`; `common.targets.vm_id_for` is the sole derivation, frozen into the document's `roster` section at deploy (`persist_targets`). Limits: `MAX_BOXES_PER_TEAM=10`, `MAX_TEAMS=154` (identifiers 101–254).
- `ip = 192.168.<identifier>.<last_octet>` (GCP: `+1`); `vm_name` is `team1-<box>` or `<identifier>-<box>`; nakon machine name is `<box>-team<identifier>`.

Enumerate from the full lists, then filter. vmid is positional; re-enumerating a filtered list assigns wrong IDs.

## Windows and domains

Linux boxes use cloud-init; Windows boxes skip it (`common.windows_ops.is_windows_template` — the
single `"win" in name.lower()` rule every classifier imports). `bootstrap_windows_box` (guest agent)
sets static IP/gateway/DNS, the `Administrator` password, and enables `sshd` and QEMU-GA — the only
channel before networking and credentials exist. Templates are sysprepped for a fresh SID per clone.

Domains (`domain_roles.json`, `{"dc01":"dc","member01":"member"}`), per team: promote the first
`dc` box to forest `team<identifier>.local` (DC box types use an unbooted golden so each clone
specializes its own SID), join members (Windows via `Add-Computer`, Linux via nakon `domain-join`,
Alpine via `apk` + Samba's `net ads join` since its stable repos have no realmd/adcli/sssd;
membership is probed with `Win32_ComputerSystem.PartOfDomain`, `realm list`, or `net ads testjoin`).
A missing `domain_roles.json` skips domains; an invalid one is an error.

## Network and isolation

- Team bridges `vmbr<identifier>` have no physical ports. The engine has a virtio NIC per bridge plus `vmbr0`; team NICs are configured via `/etc/netplan/60-team-ifaces.yaml` (`192.168.<id>.1/24`) after a cold boot, each stanza pinned by MAC (`match: macaddress`).
- Engine iptables: `FORWARD -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP`; `POSTROUTING -s 192.168.0.0/16 ! -d 192.168.0.0/16 -j MASQUERADE`. Docker wipes `FORWARD` on every restart, so `bootstrap_scoring_engine` installs `range-firewall.{sh,service,timer}` (30 s) and `range-healthcheck.{sh,service,timer}` (60 s) to re-assert; `ensure_nat_forwarding` re-asserts at phase 3 and on redeploy.
- Red segment: `red/red01_ops.py` provisions red01 — a linked clone of the node's configured Ubuntu base template on the run's reserved vmid/IP, `net0` on the management bridge, `net1` on the run's **private per-run bridge** `vmbrR<run hex>` (`red_bridge_name(run_id)`). Netplan pins the management address on NIC 1 and `10.200.0.10/24` (`RED_SEGMENT_IP`) on NIC 2, with `192.168.0.0/16 via 10.200.0.1` (`RED_SEGMENT_GW`); the engine holds `10.200.0.1` on that bridge — the private L2 keeps those fixed addresses unique across concurrent ranges. `install_engine_rules` installs `range-red-firewall.service` + `.timer` (30 s): a routed FORWARD trio (red → teams ACCEPT, return ESTABLISHED ACCEPT, DROP toward red) plus per-team-gateway DNAT of C2 callback ports to `10.200.0.10:<port>`. Installed even when `red.c2 off`. Sliver is the default C2; `red.c2_engine mythic` keeps the legacy path. Details: [internals.md](internals.md#pointers) and `tlaloc/docs/deploy.md`.

## Snapshots

| Snapshot | When | Scope |
|---|---|---|
| `tz-base` | After boot/auth/DNS/apt prep, before plant (golden boxes) or before the post-clone sweep (team boxes) | Per VM |
| `tz-ready` | Phase 8, after every box-touching prep step: one moment for boxes, red01 and the engine | Per VM |

`tz-ready` is the **prepared** point, deliberately uncompromised: boxes are built, hardened and
planted but carry no implant; arming (day-0 seed, red loop) happens after the snapshot, so a round
can reset everything and re-arm. `redeploy-competition.py --mode prepared` does that whole-range
reset; `competition-ops.py start` re-arms it. Disk-only (`vmstate 0`); constants
`SNAP_BASE`/`SNAP_READY`. Needs ZFS, LVM-thin, Ceph, or qcow2; thick LVM falls back to
`reconfigure`/`rebuild`. Modes: [usage-agents.md](usage-agents.md#redeploy-modes).

## Nakon contract

Nakon is consumed as a CLI with `cwd = vendor/nakon` (reads `vendor/nakon/.env`). No `import nakon`, no direct MySQL. Catalog access is build-time only; bundles carry no credentials.

- `nakon randomize --platform <linux|windows> --services N --vulns N --exclude <slow> --source auto --json` → `{services, vulns}`. Budgets: `ceil(difficulty/3)` services, `difficulty` vulns, excluding `splunk`/`roundcube`.
- `nakon build --config <abs> --out bundles --json` → content-addressed bundle, shared across competitions.
- `nakon deploy --bundle … --config … [--only] [--strict] [--jobs N]` runs on the engine after `scp` to a per-run `/opt/nakon/<tag>/`. `--jobs` parallelizes across machines; per-machine step order is preserved. The engine must already have paramiko (baked into the engine template) — the deploy probes and refuses by name.

`vendor/nakon` is pinned to a release tag; develop nakon in its own repo.

## Secrets and state

Per-run secrets are generated in `deploy()` and written to `competitions/<id>/credentials.txt`
(0600) and the state document `estate-state.json` (0600, atomic; the document is the authoritative
source of the box passwords, and `credentials.txt`/`teams.json` are generated handoffs). Scoring
credlists are per box: one `<box>.credlist` per box is pushed with `event.conf` (gitignored
per-run files) — `box_creds` must match each Linux box's own list, and a legacy `linux.credlist`
alias carries the same set for `read_event_conf`.

`estate/config.py` resolves the process config from `tezcatlipoca.toml` with `TEZ_*` env overrides
— the env name for a key is `TEZ_` + the key upper-cased with dots as underscores, the `knobs.`
prefix dropped (`knobs.thin_headroom` → `TEZ_THIN_HEADROOM`); env beats the file, and an in-process
`config.activate()` override (multi-node placement) beats both. The entrypoints load `.env` from
the working directory as a plain dotenv layer, so run them from the repo/worktree root. `_SPEC` in
`estate/config.py` is the operator-facing key set; dashboard/portal handoff env vars
(`TEZ_PAUSE_FILE`, `TEZ_DASHBOARD_*`, `TEZ_OPS_*`) are internal handoffs, not config. Everything
per-run is gitignored (`estate-state.json`, `teams.json`, `credentials.txt`, `.nakon-*.json`,
`logs/`, …).

| File | Owns |
|---|---|
| `estate-state.json` | Everything the run records: identity, secrets, roster, template records and the frozen flag, placement, red01 identity, teardown progress, resource inventory; `schema_version = 2` |
| `teams.json` | Generated credentials handoff for tools that read files (verifier, scrim) |
| `credentials.txt` | The human-readable secret sheet |
| `.deploy_state.json` | Staged INPUT for `tlaloc`'s intel contract on red01 — three fields only (`box_password`, `box_creds`, `admin_password`) |

Operational invariants (resume reuse, teardown tiers, red-must-stand, stale-state refusal) are
normative in [../architecture.md](../architecture.md) and not repeated here. Timeout and pool
parameters (task waits, compose-up, worker counts) are code defaults — see
[internals.md](internals.md) and the constants named there.