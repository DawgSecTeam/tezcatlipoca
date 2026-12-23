# Internals — design notes

The "why" behind symbols, constants, and orderings. System-level material (phases, data flow,
isolation, state schemas, nakon contract, module layout) is in [architecture.md](architecture.md)
and root [../architecture.md](../architecture.md), and is not repeated here. The scrim harness is
in [scrim-harness.md](scrim-harness.md). Re-verify symbol names against the tree before relying on
them.

## common/constants.py

Single source for vmid math, snapshot names, nakon budgets, naming. Load-bearing values:

| Symbol | Value | Why |
|---|---|---|
| `PIPELINE_VERSION` | 3 | Resume/redeploy refuse state from any other version — the phase numbering is part of what the value means |
| `SCORING_ENGINE_VMID` | 1000 | Default only; `--scoring-vmid` / `knobs.scoring_vmid` overrides |
| `DEFAULT_ENGINE_MGMT_IP` / `_GW` | `10.0.0.250` / `10.0.0.1` | Static: a DHCP engine can reboot onto a new address while the recorded one goes stale. Auto-pick from `ENGINE_MGMT_BAND` (`10.0.0.251`–`.254`) only when every running guest answers the agent; an incomplete scan keeps the default and preflight refuses it unless the operator pinned `TEZ_ENGINE_MGMT_IP` |
| `MAX_BOXES_PER_TEAM`, `MAX_TEAMS` | 10, 154 | Stride-10 vmid block per team; identifiers 101–254 |
| `SNAP_BASE` / `SNAP_READY` | `tz-base` / `tz-ready` | |
| `PER_MACHINE_NAKON_BUDGET` | 2400 s | `guests/converge_ops.py` computes `max(2400, 2400 × machines)`; `run_nakon` defaults to 2400 s |
| `SLOW_SERVICES` | `splunk`, `roundcube` | Excluded from auto-randomize |
| `DISRUPTIVE_CONFIGS` | `resolv-conf-null-dns`, `apt-sources-empty`, `apt-hold-all-packages`, `dpkg-broken-hold-state` | Break DNS/apt; sort last in a pass |
| `DOMAIN_INFRA_CONFIGS` | `ADDS`, `Domain Join`, `domain-join` | Scored but never planted from `box_services.json`: `domain_ops` injects them per team with domain/DSRM vars a golden plant can't carry |
| `PIN_CHECK_OVERRIDES` | `display`, `port`, `path`, `scheme`, `status`, `credlist` | Per-pin scoring overrides for dict pins; stripped from nakon machine lists |
| `PREDOMAIN_STAGE_CONFIGS` / `FINAL_STAGE_CONFIGS` / `ACCOUNT_FILE_MODE_CONFIGS` / `POST_CLONE_CONFIGS` | sets | Stage membership; the split rationale is canonical in [architecture.md § data flow](architecture.md#data-flow) |
| `REQUIRED_VARS` | map | Curated required-var kinds: `"ip"` (machine identity, auto-filled, banned from the golden stage), `"ip:<box>"` (same team's copy of another box), `"literal"` (operator pin) |
| `GOLDEN_VMID_OFFSET` / `GOLDEN_IP_BASE` / `GOLDEN_TAG` | 150 / 240 / `tezcatlipoca-golden` | Goldens sit above the engine slot; `.240+` IPs on the anchor subnet are free because goldens convert before team boxes exist |
| `ENGINE_TEMPLATE_VMID_OFFSET` / `JUMP_VMID_OFFSET_LOW` | 140 / 130 | Engine template and jump VMs sit just below the golden block (`engine_vmid + 140`, `+ 130 + slot`) so one preflight scan covers them |
| `RED_SEGMENT_SUBNET` / `_GW` / `_IP` | `10.200.0.0/24` / `10.200.0.1` / `10.200.0.10` | These fixed addresses repeat every range, so the segment rides a per-run bridge (`red_bridge_name(run_id)` → `vmbrR<hex>`) |
| `WINDOWS_ADMIN_USER` / `NAKON_DIR` | `Administrator` / `vendor/nakon` | Windows admin account name; nakon's cwd so subprocesses read its `.env` |

## Ownership (`infra/ownership.py`)

`ownership_verdict(node, vmid, raw_tags, expect_tags)` is the one proof that every destroy path
and the preflight collision gate share, so teardown and preflight cannot disagree. Verdicts:
`OWNED` (full expected tag set present), `MARKER` (no tags but this competition's clone marker —
an interrupted clone this deploy may reclaim), `UNPROVEN` (no tags, no marker), `MISSING` (tags
present but the set incomplete). `destroy_vm_if_exists` refuses unless OWNED/MARKER. Run ids
(`run-<8 hex>`, `common/utils.mint_run_id`) are minted once per competition dir and persisted in
the state document; the comp tag is shared by every worktree running that competition ID, so
destruction identity is the full set.

## Template lifecycle

- The template's own node-side description (`tezcatlipoca-m4 hash=`, written by
  `engine/template_freeze.py`, read by `engine/engine_template_ops.py`) is the reuse authority — not
  the state document's `templates` section, which is per-comp-dir state a fresh worktree or
  dashboard workspace lacks. Every reuse/rebuild decision goes through `template_stamp_current`.
- Hash inputs split config-class (base image, pinned stage configs, per-box payload hashes, box
  user/password, SSH key) and code-class (disk-affecting function sources, normalized with `ast`
  so a comment edit is NOT drift). Excluded: team count/identifiers/IPs, `event.conf`, DB
  passwords — going from a 2-team test to an 8-team event rebuilds nothing.
- Frozen: config-class drift hard-fails naming the fields; code-class drift warns and proceeds off
  the frozen template.

## estate/destroy.py — TIERS

`TIERS = (("team_box", "jump"), ("red",), ("golden",), ("engine",), ("engine_template",), ("bridge",))`
is the only destroy order: a linked clone shares its base volume, so destroying a golden or the
engine template first fails with "base volume … is still in use by linked clone" — red01 is a
clone of the golden tier, so the `red` tier destroys it before the goldens — and a bridge cannot go
while a VM NIC still references it. `full=False` (teams-only) skips the golden and engine-template
tiers.

## Preflight (`infra/gates.py`)

`run_preflight(plan)` is the one gate before provider mutation: per share, template checks, vmid
and bridge collisions (via `ownership_verdict`), datastore headroom; then engine and jump mgmt-IP
gates, the red01 gate (`infra/red01.py`), and the nakon catalog check. Concurrent deploys are not
warned about: per-resource gates refuse real collisions, and `acquire_engine_lock`
(`nakonops/nakon_lock_ops.py`) serializes deploys sharing one engine.

## Load-bearing orderings

- **Cold boot after NIC changes** (`estate/engine_setup.cold_boot`): a guest reboot does not
  trigger the PCI rescan that reveals newly added VirtIO NICs. Netplan pins NICs by MAC
  (`match: macaddress`) because positional `ens<N>` names hold only while every NIC sits on PCI
  bus 0.
- **Docker wipes iptables on every container restart**: `range-firewall.timer` (isolation/NAT),
  `range-red-firewall.timer` (red segment) and `range-healthcheck.timer` re-assert them; the red
  unit is separate from `range-firewall.*` because the segment rules must survive independently.
- **Account-file mode pins plant last** (`.nakon-late.json`): credlist `useradd` and the red seed
  recreate `/etc/passwd`/`/etc/shadow`/`/etc/group` at default modes, so the mode pins
  (`constants.ACCOUNT_FILE_MODE_CONFIGS`) must follow every account writer.
- **Unbooted DC goldens** (`golden/golden_target_ops.unbooted_golden_boxes`): only `dc`-role box
  types — a booted shared golden would give every clone the same DomainSID. Absent
  `domain_roles.json` = empty set; present-but-invalid raises.
- **Serial creates per node** (`estate/apply.py`, `golden/`): one API writer per node — concurrent
  full clones saturate the datastore. Deletes parallelize instead (`TEARDOWN_WORKERS = 4`).
- **Red is staged, not deployed, in phase 7**
  (`red/tlaloc_ops.plant_assume_breach(deploy_implants_now=False)`): the `tz-ready` restore point
  must be a range nobody has compromised; arming happens after the snapshot. Every red step is
  fatal — a range with no working red team is a failed deploy.
- **`end` suspends the team boxes last** (`quotient/lifecycle_ops.py` → `providers.*.pause_estate`):
  every team box carrying the run's full ownership set is suspended, only while running — the
  engine, red01 and goldens stay up, and an already-paused VM is untouched on re-run. The `ending`
  marker makes the pause step retryable without the scoring API; `ended` is written only after
  every team box is paused.

Runtime gotchas that are host-agnostic (DNS fix after clone, `event.conf` before nakon, netplan
file modes, ifupdown2 state): [environment-facts.md § node runtime behavior](environment-facts.md#node-runtime-behavior).

## event.conf credlists (`quotient/setup.py`, `engine/engine_event_ops.py`)

- `build_event_conf()` rewrites a check's default `linux.credlist` to the box's own
  `<box>.credlist` and declares every box's list in `CredlistSettings` — each box its own PCR
  category; an explicit pin `credlist:` override (e.g. `domain`) stays shared and is declared too.
- `push_event_conf()` writes each `<box>.credlist` (Linux: the box credlist accounts; Windows:
  Administrator plus its `local-user-win` accounts, excluding out-of-scope decoys) plus any extra
  `<name>.credlist`, and still writes a legacy `linux.credlist` alias — unpinned from `event.conf`
  — for `read_event_conf`.
- **Ftp** authenticates against the box's own credlist. Windows FTPS used to answer
  `534 Policy requires SSL`; the base bootstrap now sets `SslAllow` + basic auth, so a Windows
  comp can score `Ftp` against its per-box list (the CDE profile still plants IIS FTP
  `plant_only` and scores :21 with a Tcp check).

## artifacts_lib

`artifacts_lib/artifacts_ops.py` is the facade re-exporting the package's public names — callers
and tests patch names there; anywhere else, patch the owning module. Collection ordering and the
run folder layout: [automated-test-artifacts.md](automated-test-artifacts.md).

## red and tlaloc

Red agent design notes: `tlaloc/docs/` (start at `tlaloc/docs/architecture.md`); its deploy
contract: `tlaloc/docs/deploy.md`. red01 provisioning: `red/`. The red segment's network design:
[architecture.md § network and isolation](architecture.md#network-and-isolation).

## Multi-node and sync

Placement, jump VMs, and golden-template sync across satellites: [multi-node.md](multi-node.md).

## packet_ops, compile-packet, run-schedule

Packet compilation and schedule windows: `config/packet_ops.py`, `compile-packet.py`,
`run-schedule.py`. The packet→range contract: [packet-profiles.md](packet-profiles.md).

## net firewall_ops

The in-path firewall seed and its verify gate: `net/firewall_ops.py`. Isolation design:
[architecture.md § network and isolation](architecture.md#network-and-isolation).

## Pointers

- Red01 identity reservation (vmid/IP selection and its preflight gate):
  [environment-facts.md § vmid occupancy](environment-facts.md#vmid-occupancy).
- Config key set and `TEZ_*` env naming: [architecture.md § secrets and state](architecture.md#secrets-and-state);
  `_SPEC` in `estate/config.py` is the operator-facing key set.
- Competition-dir resolution (`--comp-dir` outranks name lookup; `TEZ_COMPETITIONS_ROOT` →
  `./competitions` → sibling `../tezcatlipoca-competitions`): `common/comp_paths.py`.
- Teardown engine (Ownership, Inventory, journaled steps, `verify_clean` as the only exit-0 path):
  `teardown/`; orphan reclaim: `teardown/orphan_ops.py`.
- Timeout/pool parameters are code defaults: Proxmox task wait 1800 s (`infra/client.py`),
  engine `compose up` 600 s (`engine/engine_cmd_ops.start_quotient`), ADDS promotion 20 min
  (`guests/domain_ops.py`), teardown sweep `TEARDOWN_WORKERS = 4`, probe pools
  `common/utils.MAX_CONCURRENCY = 8` (under sshd `MaxSessions` 64).