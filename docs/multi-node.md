# multi-node: one competition across multiple Proxmox hosts

A competition can span up to `MAX_SATELLITES + 1` hosts (`multinode/nodes_config.py`): the **engine node** hosts the scoring engine, the engine template, and its local teams; each **satellite** hosts some teams, its own golden-template copies, and an Alpine **jump/router VM** holding the engine's gateway IP locally. Placement is decided once by `prepare()` into the state document — authoritative for every later op. Bridges are node-local L2 and the engine needs `192.168.<id>.1` on every team bridge, so satellites route through the jump VM (holds the gateway, DNATs apt-cacher, SNATs engine→box); the engine's team-to-team DROP still applies to routed traffic ([internals.md](internals.md#multi-node-and-sync)). Red keeps its source address end-to-end ([architecture.md](architecture.md#network-and-isolation)); the jump SNATs red to the team gateway and masquerades red's WAN egress, so **red's source identity survives only on engine-node teams**. The red CIDR is the single `common/constants.py` `RED_SEGMENT_SUBNET` via `net/jump_rules.red_segment_from_env()`.

The scrim refuses to start an event on a broken red path (`stage_red` runs the all-team identity check before T0). Check by hand — `--red-identity` alone proves only red's own segment, so always pass `--red-teams all` on a multi-node range:

```bash
python3 verify-competition.py competitions/<id> --red-ip <red mgmt IP> \
    --red-identity --red-teams all
```

## `nodes.json`

A per-run input: `--nodes <path>` points at it (the dashboard writes one per run). Without `--nodes` the cwd `nodes.json` is used; with neither, the run is single-node and an explicit `--engine-node`/`--team-node` is **refused rather than silently dropped** (`deploy_lib/placement.py`). The shape is the `NodeRecord` fields validated by `multinode/nodes_config.py:load_nodes_config` — no secrets in the file; real per-host values: `infrastructure-status.md`. Three keys carry a rule an operator can get wrong:

- **`token_env` must be unique per record** — `load_nodes_config` refuses duplicates.
- **`jump_mgmt_ip`** pins the satellite jump's mgmt address; empty walks down from `JUMP_MGMT_IP_BASE` per slot. Preflight sweeps running guests' agent IPs on every hosting node and refuses collisions — assign explicitly on a shared mgmt LAN.
- **`mgmt_bridge`** is that node's management bridge (`placement_record.mgmt_bridge_for()`); the engine, engine-template build VM and jump VM attach `net0` there.

`in_path` firewalls on satellite teams are refused while building the plan.

## Placement and vmids

`create-competition.py ... [--team-node 150=<node-b>] [--engine-node <node-a>]` (`--plan-only` previews). `multinode/placement_planner.py` probes each node and packs teams by capacity-fill; a node is eligible only if **every box template exists on it**, and the engine node must have an `engine_base_vmid`. Overrides win outright. The decision table is written into the state document and is authoritative: **the node pins are ignored once a placement is recorded** (destroy first to re-place); `placement_record.activate_placement` + `infra/client.py:register_node_routes` make every later node-scoped call land on the owning host.

Vmids derive from `common/constants.py`'s offsets (`GOLDEN_VMID_OFFSET`, `ENGINE_TEMPLATE_VMID_OFFSET`, `JUMP_VMID_OFFSET`) over the engine vmid plus `common/targets.vm_id_for()` for team boxes, slot stride folded in by `placement_record.golden_vmid_for_slot()` / `jump_vmid_for()`. **Each satellite builds its own golden set** (linked clones can't cross hosts) with identical planted content. A jump VM that never comes up **aborts the deploy**. Verify, redeploy and destroy activate the placement record first; a full teardown also destroys every slot's golden set and the jump VMs.

## Template copies

Satellites need their own copies of every box template plus an Alpine base (the jump clone source, name-matched by `jump_template`, default `alpine` — `net/jump_ops.find_jump_template`). When the requested name is absent on a node, `golden/golden_target_ops.resolve_template_name` falls back to the alternate name with or without `-fix`.

```bash
python3 sync-template.py --template <box-template> --from <node-a> --to <node-b> [--dry-run]
```

This is the one operation with no API-only form: the API refuses `vzdump`'s `stdout`, so a manual move is `vzdump` → transfer (keeping the vzdump filename pattern) → `qmrestore`. **Nodes must accept root SSH keys** for this; the API-only deploy path itself never needs node SSH. A host without it gets a template by building it there, not by syncing.

## Invariants

- The engine, engine template and routing pivot are singular and always co-located with slot 0; red01 is on the engine node, the jumps carry the red segment to satellite teams.
- The recorded placement beats the ambient config, `nodes.json` and CLI pins for every op against an already-placed competition.
- Engine and jump mgmt IPs are swept against running guests on all hosting nodes — assign explicitly on a shared mgmt LAN when other engines hold the defaults ([environment-facts.md](environment-facts.md#vmid-occupancy)).
