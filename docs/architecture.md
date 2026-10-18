# Architecture

`create-competition.py` (→ `deploy.py` → `deploy_lib/`) builds a per-competition scoring range in
eight phases: generate Quotient config and a nakon machine list, provision Proxmox through `estate/`
(the one component that mutates real infrastructure), bootstrap the scoring engine, plant services
and misconfigurations with nakon. Quotient scores; nakon provisions. The engine is the only host
with a NIC on every team bridge — SSH jump host, nakon execution host, NAT gateway. Team isolation
is iptables on the engine, not bridge separation.

There is one pipeline version. A deploy refuses a state document written by a different
`pipeline_version`; teardown and redeploy refuse a document without a `run_id`.

Per-symbol rationale: [internals.md](internals.md). Open problems: [known-issues.md](known-issues.md).

## Layout

| Path | Purpose |
|---|---|
| `*-competition.py`, `compile-packet.py`, `sync-template.py`, `generate-packet.py`, `run-schedule.py` | Thin CLIs. Hyphenated, so not importable; `pipeline_api.py` is the import surface for `redeploy-competition.py` |
| `deploy_lib/` | Deploy pipeline: `cli`, `runner`, `prepare`, `context`, `placement`, `estate_inputs`, `golden_plan`; `phases/` holds the eight phase functions |
| `infra/` | Everything that touches Proxmox: `client`, `guest_exec`, `lifecycle`, `ownership`, `console`, `gates` |
| `nakonops/` | Nakon surface: config generation, pin validation, bundle build, engine flock, `run_nakon` |
| `golden/` | Golden set: build, plant, convert to template, slot arithmetic, disk sizing |
| `engine/` | Engine template lifecycle (hash, freeze, build) and engine bootstrap/identity/health/event steps |
| `guests/` | Per-box hardening, AD forests (`domain_ops`), Alpine/Ubuntu/apt shims |
| `multinode/`, `net/` | Placement, satellite jump VMs, template sync, in-path pfSense firewalls |
| `redeploy/`, `teardown/`, `verifier/` | Redeploy modes, teardown engine, post-deploy gate package |
| `quotient/setup.py` | `event.conf`, team seeding, unpause, injects; `_SERVICE_TO_CHECK` map |
| `common/` | `constants` (vmid math, limits, stage membership, snapshot names), `targets`, `ssh_ops`, `windows_ops`, `timing`, `utils` |
| `estate/` | The infrastructure mutator: `state`, `config`, `apply`, `engine_setup`, `destroy` (tier order) |
| `red/`, `run-agent-scrim.py`, `scrim-report.py` | Red/blue agent scrim ([scrim-harness.md](scrim-harness.md)) |
| `tlaloc/` | The red teamer as a self-contained folder (package, tests, docs, unit). Staged to red01 by `red/tlaloc_ops.py` when a Compfile says `red.engine tlaloc`; the default stays badauto |
| `vendor/nakon` | Submodule pinned to a release; CLI-only catalog access and bundle builder |

## Phases

`--from-phase N` needs state from the same pipeline version and is refused if the state never saw
the earlier phases complete (`--force-from-phase` overrides).

1. **Reclaim + local reset** — a deploy destroys nothing a run owns: a leftover team box, engine,
   jump VM or bridge is a preflight *refusal* naming `destroy-competition.py`. This competition's own
   templates are kept and adopted (reused by hash in phases 2/4, rebuilt only on drift). Phase 1
   itself reclaims only the untagged interrupted clones carrying this competition's clone marker,
   resets `.nakon-domain-*` / `.postclone-swept`, and clears the previous teardown's journal. Skipped
   when `--from-phase > 1`.
2. **Engine template + engine create** — the template hash covers base image vmid, pinned
   `quotient_ref`, and the `bootstrap_scoring_engine`/`create_engine` code: reuse on match, rebuild
   on drift, and never rebuild while frozen (config drift fails, code drift warns). Then each team
   bridge, then the engine clone with one NIC per bridge in NIC order, then `cold_boot` — a guest
   reboot would not surface new VirtIO NICs. Multi-node adds per-satellite jump VMs (pool of 4) and
   `routing_ops` gates engine→jump reachability first.
3. **Prepare engine** — `.env` before `compose up` (fresh Postgres volume, empty scoring DB every
   run), push `event.conf`/`linux.credlist`, re-assert NAT.
4. **Golden set + team-box clone** — one full clone per box type on the anchor team's subnet at
   `.240+`, the golden plant (the one *strict* pass, under the `tz-base` rollback guard), cloud-init
   clean, `qm template`. A non-green plant must not convert; a partially converted set has no
   resume. Every team box is then a linked clone of its golden (an unmanaged box clones its own
   template), followed by bootstrap, waits, auth, DNS, apt and `tz-base`. Clones inherit golden
   mistakes.
5. **Firewall bootstrap** — only with an `unmanaged` + `in_path` box: generate one pfSense
   `config-team<id>.xml` per team, push over SSH via the engine (clones boot as 192.168.1.1), wait
   for SSH on the WAN address, then cut the engine over (`192.168.<id>.1` → `192.168.<id>.0/24 via
   172.31.<id>.2`). A gate proves every team subnet routes through its firewall; the cutover is
   idempotent so a `--from-phase 5` resume re-pushes safely.
6. **Pre-domain pass** — the pre-domain stage (sshd/sudoers touchers) on every team box (lenient),
   then `fix_services_on_boxes` on Linux only. `.postclone-swept` lets a resume skip it.
7. **Domains → final → beacons → account-file modes → `tz-ready`** — per-team AD forests
   concurrently (serial within a team), then the disruptive/boot-hostile stage *after* the joins,
   then beacons, the assume-breach seed, the account-file-mode pins pass (it must follow every
   account writer of the deploy), then `tz-ready`.
8. **Seed** — poll Quotient, `seed_teams`, `unpause_engine`, `create_injects`, each gated on
   state-document flags. Opt-in (Compfile `portal 1`): the student portal ([portal.md](portal.md)).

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
  → content-addressed bundles (vendor/nakon/bundles/, cached by config hash)
  → engine /opt/nakon/<run-tag>/  (`nakon deploy --bundle --config [--only] [--strict] [--jobs N]`)
```

- `Compfile` (`name`/`scenario`/`difficulty`) and `boxes.json`
  (`name`/`template`/`cpu`/`memory_mb`/`disk_gb`/`last_octet`) are the only required inputs;
  `users.json` and `domain_roles.json` are optional.
- `box_services.json`/`box_vulns.json` are per box type, so every team defends the identical set and
  Quotient wildcard checks (`192.168._.<octet>`) hold.
- Stage membership and the ordering reason for each pass live in `common/constants.py`
  (`PREDOMAIN_STAGE_CONFIGS`, `FINAL_STAGE_CONFIGS`, `ACCOUNT_FILE_MODE_CONFIGS`). The rule: the
  golden carries what is identity-free and boot-safe, pre-domain must precede the joins (they
  authenticate over SSH), final must follow them (joins reboot members and need DNS/apt), and
  account-file-mode pins come last.
- Bundles are built operator-side; the engine never sees vulndb credentials. `--only` scopes a deploy
  without changing bundle content.

## Targets

`targets.enumerate_targets(teams, boxes)` yields one entry per `(team, box)`; `vm_id_for` is the sole
vmid derivation (positional: enumerate the full lists, then filter, or IDs land wrong). Naming:
`vm_name` is `team1-<box>` or `<identifier>-<box>`, the nakon machine name `<box>-team<identifier>`,
the IP `192.168.<identifier>.<last_octet>`. Limits are `common/constants.py`.

## Windows and domains

Windows boxes skip cloud-init; the classifier is `common.windows_ops.is_windows_template` and every
caller imports that one rule. `bootstrap_windows_box` (guest agent, base64 PowerShell) is the only
channel before networking and credentials exist: static IP/gateway/DNS, the `Administrator`
password, `sshd` and QEMU-GA with a port-22 rule. Templates are sysprepped for a fresh
hostname/SID per clone.

Domains come from `domain_roles.json` (`{"dc01":"dc","member01":"member"}`), per team: promote the
first `dc` box to forest `team<identifier>.local`, wait for agent → `sshd` → AD Web Services → DNS
SRV, then join members (Windows `Add-Computer` after repointing DNS, Linux via nakon `domain-join`).
Each rebooting step is its own single-machine nakon pass; membership is probed and transient
failures retry 3×. A missing `domain_roles.json` skips domains; an invalid one is an error in
`golden_target_ops.unbooted_golden_boxes` and `verifier.domains.check_domains`. DC box types use an
unbooted golden so each clone specializes its own SID.

## Network and isolation

- Team bridges `vmbr<identifier>` have no physical ports. The engine holds a virtio NIC per bridge
  plus `vmbr0`, addressed by `/etc/netplan/60-team-ifaces.yaml` after a cold boot so new NICs
  enumerate.
- Engine iptables: `FORWARD -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP` at line 1, and
  `POSTROUTING ... ! -d 192.168.0.0/16 -j MASQUERADE`.
- **Docker wipes `FORWARD` on every restart**, so the engine runs `range-firewall.{sh,service,timer}`
  (after `docker.service`, 30 s) to re-assert both rules plus
  `range-healthcheck.{sh,service,timer}` (60 s, offset from :00/:30). `ensure_nat_forwarding`
  re-asserts at phase 3 and on redeploy.
- Red provisioning is shared by both agents (`red.engine`: `badauto` default or `tlaloc`,
  [internals.md](internals.md#red-and-tlaloc)); identity is owned by `../bad-auto`
  (`badauto/deploy/engine_nat.py`, `deploy.red_mode`), installed as a `bad-auto-firewall` unit + 30 s
  timer. **routed** (default) puts red01 on a private per-run bridge (`vmbrR<run hex>`) with the
  engine holding gateway `.1` and red01 `.10` — the private L2 is what makes those fixed addresses
  unique, since on the shared management bridge every range's engine would claim `.1`. Attacks keep
  the red source end-to-end; scoring still sources from the team gateway. **masq** MASQUERADEs red01
  into the team gateways, indistinguishable from scoring. Both: `FORWARD ACCEPT red→192.168.0.0/16`,
  ESTABLISHED accept ahead of the DROP, `FORWARD DROP` toward red. Beacon C2 is a DNAT from the team
  gateway to red01. `verify-competition.py --red-identity` proves the routed source survives.

## Snapshots

| Snapshot | When | Scope |
|---|---|---|
| `tz-base` | After boot/auth/DNS/apt prep, before the golden plant (goldens) or before the post-clone sweep (team boxes) | Per VM |
| `tz-ready` | End of phase 7, after sweep, hardening, domains | Per VM |

Disk-only (`vmstate 0`, fsfreeze via guest agent). The golden `tz-base` guards a failed golden plant
(pre-conversion only; a template cannot roll back). Needs ZFS, LVM-thin, Ceph, or qcow2 on file
storage; thick LVM falls back to `reconfigure`/`rebuild`. Redeploy modes:
[usage-agents.md](usage-agents.md#redeploy-modes-cheapest-first).

## Nakon contract

Nakon is consumed as a CLI with `cwd = vendor/nakon` (reads `vendor/nakon/.env`). No `import nakon`,
no direct MySQL, no vulndb-cli. Catalog access is build-time only; bundles carry no credentials.

- `nakon randomize --platform <linux|windows> --services N --vulns N --exclude <slow> --source auto
  --json` → `{services, vulns}`. Budgets derive from `difficulty`, excluding the slow services named
  in `common/constants.py`.
- `nakon build --config <abs> --out bundles --json` → `{bundle_id, path, cached, plans, machines}`;
  content-addressed, shared across competitions; operator-side builds serialize on a lock.
- `nakon deploy --bundle … --config … [--only] [--strict] [--jobs N]` runs on the engine after `scp`
  to a per-run `/tmp/nakon-<tag>` → `/opt/nakon/<tag>/`. `--jobs` parallelizes across machines;
  per-machine step order is preserved. Staging dirs are removed only by the run that created them.
  The engine must already have paramiko (baked into the engine template) — the deploy probes and
  refuses by name rather than installing into the engine's python.

`vendor/nakon` is pinned to a release tag: `cd vendor/nakon && git checkout vX.Y.Z`, commit the
pointer. Develop nakon in its own repo.

## Secrets and state

Per-run secrets are generated in `deploy()` and written to `competitions/<id>/credentials.txt` (0600)
and the state document `estate-state.json` (0600, atomic write). The document is the only copy of the
box passwords; its section map and API are in [internals.md](internals.md#estate).

`estate/config.py` resolves the process config from `tezcatlipoca.toml` with `TEZ_*` env overrides —
`TEZ_` + the key upper-cased with dots as underscores and the `knobs.` prefix dropped
(`knobs.thin_headroom` → `TEZ_THIN_HEADROOM`); env beats the file. Entrypoints load `.env` as a plain
dotenv layer with those same names, and neither file is ever rewritten. `vendor/nakon/.env` holds
vulndb credentials. Everything per-run is gitignored.

| File | Owns |
|---|---|
| `estate-state.json` | Identity, secrets, roster, template records and the frozen flag, placement, teardown progress, bookkeeping, resource inventory |
| `teams.json` | Credential handoff for the tools that read files rather than the document (verifier, scrim, bad-auto) |
| `credentials.txt` | The human-readable secret sheet |

Marker files: `.postclone-swept` (removed by phases 1 and 4, written only after a clean sweep;
`run-agent-scrim.py` skips it), `.nakon-domain-<team>-*.json` (AD chain progress),
`.nakon-golden-slot<N>.json`. `deployed_endpoint` + `scoring_vm_id` are the stale-state guard.

## Invariants

- `common.targets.vm_id_for` is the sole vmid derivation; the deploy freezes it into the document's
  `roster` section, and a reordered `boxes.json` refuses.
- A resume reuses the original per-run secrets; `infra.gates` refuses to resume without the state
  document. Never point a document at another host or engine vmid — its recorded VMs are not there,
  so nothing could own or reclaim them (`gates.check_stale_estate_state`).
- Teardown destroys the document's recorded inventory; a full teardown that finds no recorded
  `golden`/`engine_template` resources still reclaims them by vmid math (`teardown_templates`).
- `config_ops.collect_teams` builds the roster keys `team1`..`teamN` and `enumerate_targets`
  special-cases `team1` (its boxes carry the golden-anchor `team1-<box>` names): the pipeline assumes
  a team literally named `team1`.
- `event.conf` reaches the engine before nakon runs. Phase 8 sub-steps are flag-gated because
  `unpause_engine` is not idempotent.
- On fresh clones the NOPASSWD sudoers grant lands before the DNS fix.
- The golden plant is the only strict pass and `qm template` is the checkpoint; clones inherit golden
  mistakes.
- A deploy never tears down a range. Linked clones still die before their golden templates, and
  `estate/destroy.py`'s `TIERS` (team boxes and jumps, goldens, engine, engine template, bridges) is
  the only thing that decides it — a clone shares its golden's base volume.
- Golden sets are per-competition; tear them down when the run's goal is met. Teams-only teardown is
  a mid-run mode.
- The competitor packet omits `box_vulns.json` (it would spoil the exercise). Pinned
  `box_services.json`/`box_vulns.json` make reruns deterministic and enable bundle cache hits.
- `wait_for_*` helpers poll with timeouts; a phase aborts only when every target is unreachable
  (systemic), never because one box was slow.

## Security

- All passwords are generated per competition; the repo is public, so fixed literals are guessable.
- The resource inventory records identifiers, tags and vmids only; passwords live in the document's
  `secrets` section (0600).
