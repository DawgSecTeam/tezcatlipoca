# Usage — agents

Non-interactive driving: flags, pre-authored configs, machine-readable validation. One-time setup: [usage-people.md](usage-people.md#prerequisites-per-proxmox-host). Central runs + MCP: [tezcatlipoca-dashboard](https://github.com/DawgSecTeam/tezcatlipoca-dashboard) (address/token: `infrastructure-status.md`, gitignored).

## `create-competition.py`

| Flag | Effect |
|---|---|
| `--competition NAME` | Deploy straight away if `Compfile` + `boxes.json` exist; otherwise create |
| `--comp-dir PATH` | Explicit workspace path (outranks `--competition` lookup) |
| `--teams N` | 1–154 (`MAX_TEAMS`) |
| `--team-identifiers IDS` | Team subnet identifiers (outranks `TEZ_TEAM_IDENTIFIERS`) |
| `--auto-block` | Pick the first free identifier block if the default collides |
| `--engine-mgmt-ip IP` | Static engine management IP (outranks `TEZ_ENGINE_MGMT_IP`) |
| `--platform proxmox\|gcp` | Estate backend (default proxmox); recorded in `identity.platform` |
| `--nodes PATH` | Multi-node `nodes.json` (`--team-node` / `--engine-node` pin placement) |
| `--replant-goldens` | Clear golden plant checkpoints so every golden is re-planted |
| `--hold-start` | Stage the prepared range; start later via `competition-ops.py start` |
| `--yes` | Skip the confirm prompt |
| `--scenario TEXT`, `--difficulty N`, `--box-username NAME`, `--credlist-usernames A,B,C` | New competitions only (difficulty 1–10; box username default `ubuntu`; credlist exactly 3, default `admin,user1,user2`) |
| `--scoring-vmid N` | Engine vmid (default 1000) |
| `--from-phase N` | Resume at phase N; `N > 1` skips phases 1–2 |
| `--force-from-phase` | Allow `--from-phase` past phases the state never saw complete |
| `--plan-only` | Print the plan; touches no infrastructure |

Box selection (`collect_boxes()`) is always interactive — pre-author the competition to avoid it.
Run `--plan-only` before any real deploy. A gcp run needs `[gcp]` config and takes no `--nodes`.

### Resuming

Phases: [architecture.md](architecture.md#phases). A failed deploy prints its phase and the resume
command. `--from-phase N` is refused when `N > last_phase + 1` or the state's `pipeline_version`
differs. Phase 8's steps are flag-gated in `estate-state.json` — clear a flag to force its step.

## Pre-authoring

```
competitions/<id>/Compfile     # name, scenario, difficulty
competitions/<id>/boxes.json   # name/template/cpu/memory_mb/disk_gb/last_octet
competitions/<id>/users.json   # optional: {"box_username": "...", "credlist_usernames": [3 names]}
```

Definitions live in the sibling `tezcatlipoca-competitions` checkout (resolution order:
[internals.md § pointers](internals.md#pointers)). Then
`python3 create-competition.py --competition <id> --teams N --yes`.

### Pinning

Services/misconfigs are randomized by default, then written out so a rerun reproduces them. To
choose them, write either file, keyed by box **type** (every team gets the same set so Quotient's
wildcard checks hold): `box_services.json` `{"web01": ["apache"]}`, `box_vulns.json`
`{"web01": ["suid-find", ...]}`. `ADDS` and `Domain Join` never go here — they are driven by
`domain_roles.json`.

```bash
cd vendor/nakon
python3 -m nakon catalog list --json
python3 -m nakon catalog check --boxes-json /abs/path/competitions/<id>/boxes.json \
                               --box-vulns /abs/path/competitions/<id>/box_vulns.json \
                               --box-services /abs/path/competitions/<id>/box_services.json
```

`catalog check` catches typos, platform mismatches, and missing vars. The pinned submodule shows
mechanism only — check the remote catalog before concluding something is unsupported.

## `generate-packet.py`

`python3 generate-packet.py competitions/<id>` renders `packet.md`, a team-agnostic competitor
briefing. Reads `Compfile`, `boxes.json`, `box_services.json`; never reads `box_vulns.json`.

## `verify-competition.py`

```bash
python3 verify-competition.py competitions/<id> [--engine-ip IP] [--admin-password=PW] [--strict-services] [--allow-unverified GATE]...
```

Use `--admin-password=PW` (equals form) so a leading `-` isn't parsed as an option.

| Gate | Checks |
|---|---|
| `logins` | Every team and admin `POST /api/login` returns 200 |
| `services` | Services UP in the latest round; informational unless `--strict-services` |
| `pins_registered` | Every pinned service's `<box>-<Display>` check exists in Quotient |
| `isolation` | The `FORWARD` DROP is present; with 2+ teams cross-team traffic is blocked. Unprovable → SKIP |
| `firewall_in_path` | Engine routes the team subnet via `172.31.<id>.2`; non-gating SKIP without a firewall |
| `portal` | The student portal (Compfile `portal 1`) answers; SKIP when the comp runs none |
| `remote_access` | Headscale access matches the comp's enrollment; SKIP when not enabled |
| `misconfig` | Each verifiable misconfig is identically present on every team |
| `injects` | Engine inject count matches `injects/`; informational when the comp ships none |
| `round_loop` | Rounds are advancing and the latest is fresh |
| `telemetry` | Declared telemetry feeds are indexing, per team |
| `plant_coverage` / `degradations` | `plant_coverage_failed` recorded in state; the tolerated-failure ledger recorded and empty |
| `domains` | AD promotion, joins, DomainSID uniqueness; fail-closed on malformed `domain_roles.json` |
| `red_identity` / `red_teams` | With `--red-identity` / `--red-teams all`: red's segment source survives to the boxes; one box per team reachable from red01 |
| `packet_creds`, `packet_accounts` | With `--packet <profile>`: published credentials match; decoy accounts exist |

**Gates are PASS / FAIL / SKIP; a gating SKIP is non-passing** unless waived with
`--allow-unverified <gate>` (never waives a FAIL). Structurally inapplicable cases are
`[informational]`. `--freeze` refuses (exit 3) when a freeze-grade gate — strict services,
`red_identity`, `red_teams`, plus the packet gates for a packet comp — is absent, SKIP, or waived.
Other flags: `--expect-no-vulns`, `--fix-round-loop`, `--freeze` / `--unfreeze --confirm-unfreeze`,
`--interim`. Inputs: engine IP from the state document, team creds from `teams.json`, admin
password from `credentials.txt`.

## `redeploy-competition.py`

Restores a subset of a live range's boxes without teardown.

```bash
python3 redeploy-competition.py --competition <id> [selection] [--mode M] [--dry-run] [--yes]
```

Selection (AND-combined; none = every box): `--teams 2,team3,104`, `--boxes web01,db01`,
`--platform linux|windows`. `--dry-run` prints targets and existing snapshots — always first.

### Redeploy modes

| Mode | Does | Use when |
|---|---|---|
| `rollback-ready` (default) | Roll back to `tz-ready`, restart, wait for SSH | Box was fine at hour zero |
| `prepared` | Roll the **whole range** back to `tz-ready` (boxes, red01, engine); refuses a partial selection. Re-arm with `competition-ops.py start` | Rerunning a round on a kept range |
| `rollback-base` | Roll back to `tz-base`, rerun DNS/auth/plant/hardening, retake `tz-ready` | `tz-ready` is also bad |
| `reconfigure` | No rollback; rerun that chain on the live box | Service died, box otherwise keepable |
| `rebuild` | Destroy, re-clone from the **golden template**, retake both snapshots | VM gone or won't boot |
| `reset` | Per-box ladder `tz-ready` → `tz-base` + replant → golden rebuild, probing each rung | Unknown damage depth |
| `resync` | Pull engine-authoritative secrets into state, re-set box passwords via guest agent | Credential drift |
| `engine-recovery` | Destroy the engine VM, re-clone from the engine template (Proxmox only); DB starts **empty**, then `--from-phase 8` | Engine broken or deleted |

`--reset-event` (with `rollback-ready`/`rollback-base`/`reset`) also restarts the event from the
engine template and reruns the seed, re-anchoring injects at now. Every mode except `reconfigure`
discards the team's changes and confirms unless `--yes`. Needs `tz-base`/`tz-ready` snapshots
(thick LVM has only `reconfigure`/`rebuild`), and the state's original `box_password`/`box_creds`
must match the Linux boxes' `<box>.credlist` files in Quotient (the legacy `linux.credlist` alias
carries the same set).

## `destroy-competition.py`

Thin CLI over `teardown/` (Ownership, Inventory, step plan, journaled engine, `verify_clean`).

```bash
python3 destroy-competition.py --competition <id> --yes              # full teardown (default)
python3 destroy-competition.py --competition <id> --teams-only       # mid-event; keep templates
python3 destroy-competition.py --competition <id> --team team2       # single-team teardown
python3 destroy-competition.py --competition <id> --end-of-competition  # required if frozen
python3 destroy-competition.py --orphan-comp <id> --orphan-run run-<hex> [--allow-templates]  # comp dir gone
```

Also: `--keep-red` (keep red01 up), `--artifacts-timeout SEC` (evidence collection bound, default
45 s); the scrim harness's `--keep-templates` is the same keep-templates mode from the harness side.
Full teardown removes team boxes, engine, bridges, golden and engine templates (clones first).
**Exit 0 = estate verified clean** for this deploy's ownership set — evidence archived into
`competitions/<id>/.automated-tests/<run-id>/` before anything is destroyed (no skip flag). Frozen
competitions refuse without `--end-of-competition`. Requires a `run_id` in the state document;
`teams.json`/`boxes.json` are optional.

### Run ownership

Each deploy mints a `run-<hex>` id and tags everything it creates; teardown requires the full set
(`tezcatlipoca` + `comp-<id>` + `run-<id>`) — same comp with a different run id, an untagged VM
without this competition's clone marker, or state without a run id are all refused. The workspace
holding `estate-state.json` is the sanctioned reclaim path: destroy (or `--teams-only`) from it
**before** discarding it; if that already happened, `--orphan-comp <id> --orphan-run run-<hex>`
reclaims by the VMs' own tags (templates need `--allow-templates`). Full rules and rationale:
[AGENTS.md](../AGENTS.md). Template reuse after `--teams-only` keys on the `tezcatlipoca-m4 hash=`
stamp on the template itself, so the next deploy of the same competition adopts kept templates
even from a fresh worktree.

## Central runs (the dashboard)

Range runs go to the central dashboard (address/token: `infrastructure-status.md`) via its web UI or
MCP tools (`submit_run`, `watch_run`, `get_run_events`, `cancel_run`, `get_run_log`,
`get_artifacts`). It runs the same drivers in a per-run engine worktree at the pinned ref against a
per-run workspace (`--comp-dir`); `watch_run` pushes stage events — wait for the push, don't poll
logs. Runs are parallel, including two of one competition; preflight/locks refuse provable clashes.
Give concurrent ranges distinct `--scoring-vmid` and `--team-identifiers`. Direct driver runs are
the recovery path only.

## Manual scrim runs

Use the prepared entry point rather than assembling a worktree, `.env`, SSH key and `vendor/nakon`
by hand:

```bash
tools/scrim-run.py --ref <branch-or-sha> --competition <id> \
    --comp-dir <data>/runs/<run>/comp --teams 2 --duration-min 30 \
    --blue-concurrency 2 --skip-deploy --keep-range
```

Blue/red model names come from the environment, never from code: `TEZ_SCRIM_BLUE_MODEL` /
`TEZ_SCRIM_RED_MODEL` (or the `--blue-model`/`--red-model` flags); the decision model name is
`TEZ_CLEF_MODEL` or a competition's `red.clef_model`.

## Long-running deploys

Manual/recovery only — range runs go through the dashboard. Detach, don't wrap in `timeout`:
`setsid nohup python3 -u create-competition.py --competition <id> --teams <N> --yes > logs/<id>.log 2>&1 < /dev/null &`
from the worktree root, then poll the log. Kill by process group (`kill -TERM -<pid>`), never
`pkill -f`. Full guidance and the practice-run worktree rule: [AGENTS.md](../AGENTS.md).