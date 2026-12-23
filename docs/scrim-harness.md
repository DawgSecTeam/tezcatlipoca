# Scrim harness

Design notes for `run-agent-scrim.py` (lifecycle orchestrator), `scrim-report.py` (interaction scoring) and `red/tlaloc_ops.py` (the red deployment the scrim shares with phase 7). Packages: `scrim/`, `scrim_report/`. Numeric gates and what each means: [rehearsal-gates.md](rehearsal-gates.md); thresholds live in `scrim_report/gate_table.py` (`GATES`, `RESTORE_TTR_GATE_MIN`) and `scrim_report/red_side.py` (`STALL_SEC`, `REAKILL_GAP_SEC`).

Cross-module calls are module-qualified (`procs.run_tree`, `quotient_api.qget`), so tests patch where a function is *defined*. `log` is from-imported; patch it in the module under test.

## run-agent-scrim.py

Stages: author (optional) → deploy → verify + fire test → blue agents (opencode, fresh session per cycle) → red01 staged with tlaloc through the same planter phase 7 uses → feeds and monitoring to the deadline → evidence capture → teardown (red01 + range, unless `--keep-range`; `--keep-templates` keeps the golden + engine templates — [internals.md](internals.md#template-lifecycle)). Run dir: `competitions/<comp>/.automated-tests/<run-id>/`, `--run-dir` overrides. Before red01 is destroyed the harness collects `RED-TEAM.md`, `BLUE-TEAM.md`, `REPORT.md`, `evidence/**` and the scrim verdict into `test.json` ([automated-test-artifacts.md](automated-test-artifacts.md)).

- Fresh opencode session per cycle; every prompt embeds the exact SSH and inject-submit commands. Blue sessions launch sequentially — concurrent opencode boots race its DB.
- One scrim per resolved range workspace: a flock under `~/.tezcatlipoca/locks/` (`scrim/lock_ops.py`) refuses a second scrim, naming the holder.
- Red dials a public LLM endpoint directly from red01; the reverse tunnel exists for operator-side endpoints only.

### Staging

`RUNTIME_FILES` (`teams.json`, `estate-state.json`, `credentials.txt`, `nakon-config.json`, `packet.md`, `event.conf`) are regenerated per deploy and never copied into a new competition; the skip/re-copy set is `scrim/staging.py` (`stage_author`, `creds_from_files`, `stage_deploy`) — all secrets come from the state document, `teams.json` and `credentials.txt`. `deploy.log` carries full stdout+stderr. The `stage_verify` fire test (`scrim/fire_test.py`): stop nginx on team1 web01, require DOWN on the scoreboard **and** a dead HTTP probe from the engine's path, restore, re-prove; any miss aborts before T0 — failing closed is cheap. Other verify failures stay warnings.

### Quotient sessions

The harness shares one cookie jar per account and never logs in ad hoc (`./qlogin` only after `{"error":"Forbidden"}`) (`scrim/quotient_api.py`). The services API keys on the engine's team **IDs** (1, 2, …), not the subnet identifier (101, 102); the latter returns `Forbidden` even with a valid cookie (`_team_tid`).

### Blue agents

- opencode's base prompt is large: the advertised context must leave room under the endpoint's real capacity or the session self-compacts fatally. Per-endpoint budgets: `scrim/blue_agent.py`; `--reasoning-effort` is cloud-only.
- `api_key` (`scrim/llm_endpoints.py`): the default endpoint is the club gateway (`litellm`), keyed by `TEZ_LITELLM_API_KEY`; an operator-side endpoint gets `TEZ_SCRIM_API_KEY` first, then `OPENROUTER_API_KEY`, else the literal `local`. Red's key is pushed separately to red01 as `TLALOC_LLM_API_KEY` in `/etc/tlaloc/env`.
- Launch opencode only as `bash -c 'exec opencode run …'` in its own process group with `stdin=DEVNULL`; the timeout path `os.killpg()`s. Per-team `HOME`/XDG keep the state DB and logs in the run dir.
- `blue_feed_loop` is serialized per **endpoint model** (one lock per distinct base-URL+model pair) and staggers starts. Only team2 has its own endpoint flags (`--blue2-base-url`/`--blue2-model`); every other team shares the default. Pacing and per-cycle deadline: `CYCLE_TARGET_PERIOD`/`CYCLE_TIMEOUT` (`scrim/core.py`; `TEZ_CYCLE_TIMEOUT` overrides).
- `finalize_blue_narratives` runs before capture: a team whose cycles timed out, crashed or never started has no REPORT.md, so the harness files its own record, labelled harness-synthesized.
- Cycle prompt (`scrim/blue_prompt.py`): notebook first, then EXACTLY ONE change/fix action; priority restore > near-due inject > one hunt item. ROE in every prompt: never attack the engine; never change the scoring-check accounts.
- `reanchor_injects` (`scrim/inject_sync.py`): inject offsets resolve at deploy time, so right after T0 they are re-resolved at now and pushed via UpdateInject (`POST /api/injects/{id}`), matched by title, re-listing every attachment under keep-files (UpdateInject deletes unlisted ones). Unconditional and idempotent; unordered offsets abort before the event.

### Monitoring and clock

- `monitor_loop` snapshots the scoreboard from T+0; `scoreboard-state.jsonl` is the structured source of truth, `monitor.log` human-readable. Red's `events.jsonl` and newest report are pulled every snapshot.
- t0 is captured **after** `stage_red` returns: red setup can take tens of minutes and mustn't count against `--duration-min`. Red starts its loop **at T0**, after the seed and pre-T0 verify — an opening takedown before T0 would make blue start against an outage it never saw (`scrim/cli.py` starts `red_link.start_red_director()` after the T0 marker).
- The window is authoritative: `supervise_workers` stops at the deadline plus `EVENT_END_GRACE` (`scrim/supervisor.py`).

### Red

`stage_red` (`scrim/red_stage.py`) refuses T0 unless, in order: `verify_tlaloc_seeded` finds the pulled manifest readable with a stage on at least one box; `check_red_llm` proves red01 itself can dial the endpoint; `verify_red_reaches_teams` sees a reachable box on every team.

- Posture: the competition's `red.*` block (Compfile keys or its `red_yaml` file) supplies the decision model; anything omitted is tlaloc's default (`tlaloc/tlaloc/config.py`).
- Red01's slot resolution and refusals are the deploy's: `--red-vmid`/`--red-ip`, else Compfile, else recorded placement, else derived ([environment-facts.md § vmid occupancy](environment-facts.md#vmid-occupancy)).
- **LLM gate**: `--red-tunnel` (`auto` = on for operator-side endpoints) runs a reverse SSH forward with keepalive so red01 dials a tunnel-local URL (`scrim/red_tunnel.py`); `check_red_llm` curls `/models` from red01 — any HTTP answer passes, anything else aborts before T0. `red_llm_watch` repeats it every tick with hysteresis (`scrim/llm_probe.py`): one blip logs, `RED_LLM_FAIL_THRESHOLD` consecutive failures restart the tunnel once and write a durable alert.
- The day-0 seed runs `tlaloc seed` on red01 from `/opt/tlaloc`; the agent writes a per-box manifest at `/var/lib/tlaloc/intel/red/manifest.json` and the deploy pulls it to `<comp>/red/manifest.json`. All red state lives on red01 under `/var/lib/tlaloc`.
- Identity: red01 keeps its red-segment source to the engine-node teams; a satellite jump SNATs red to the team gateway. `verify-competition.py --red-identity --red-teams all` is the third pre-T0 gate.
- `pull_red_state` (`scrim/red_link.py`) waits `RED_REPORT_GRACE_SEC` for red's `report.md`, stages root-owned artifacts through `/tmp/ba`, and scps into `run_dir/evidence/red/` — direct first, then via the engine jump. `_red_ssh_ctx` takes the address from `--red-ip` or this competition's recorded identity — never a sibling checkout's config. Liveness has an out-of-band signal: `red_box_power_state` asks Proxmox (no guest networking).

### Capture and teardown

- `stage_capture` (`scrim/evidence.py`): re-logins on `Forbidden`, best-effort pauses scoring, and archives scoreboard state plus the blue workdirs. It dumps `evidence/final-scoreboard.json` **before** pausing — teardown destroys the scoring DB and the report's "Final scores" reads that dump.
- `stage_teardown` (`scrim/teardown_stage.py`): stops the LLM tunnel, pulls red's state, runs the artifact collector + `INTERACTION.md`; `teardown_red` captures `tlaloc report`, pulls the whole state dir into `<comp>/red/`, stops `tlaloc.service` and destroys red01 through the run's ownership tags. The same terminal teardown the `destroy-competition.py` CLI runs executes in-process unless `--keep-range`.

### Mid-run box resets

```bash
python3 redeploy-competition.py --competition <id> --teams N --boxes web01 --mode reset --yes
```

The engine lock it takes serializes only other engine-touching operations. The box's services go DOWN during the reset and blue's watchdog may flag it (expected). `--reset-event` composes with `reset` for full reruns.

## scrim-report.py

Reads a run dir (`evidence/red/`, `blue-team*/`, `scoreboard-state.jsonl` if present) and writes `INTERACTION.md`. The harness runs it at teardown before red01 is destroyed; when the harness never got there, the artifact step runs it (`artifacts_lib/verdict.ensure_verdict`), `ingest_verdict` folds the verdict and gate table into `test.json`, and `REPORT.md` quotes it. Score composition and why a run scoring 0 is a failed run: [rehearsal-gates.md](rehearsal-gates.md).

- Event timestamps are red01's clock, treated as UTC. `load_red_events` merges the final `events.jsonl` with in-run snapshots, filters to a window around T0 and dedupes (`scrim_report/loaders.py`); T0 is `run.json`'s `t0`, else `world.json` `meta.event_start`.
- `load_scoreboard` returns `[]` without `scoreboard-state.jsonl`; the report then runs in no-scoreboard mode — down-minutes, TTR and max-simultaneous-down are n/a, restorations inferred from re-kills and marked as such.
- `host_label` maps the team subnet's third octet to the team; box names come from the competition's `boxes.json`, and anything unresolvable degrades to the raw octet (`scrim_report/host_labels.py`).
- Evictions are not a red gate — red's health checks only see SSH-class footholds, so a red-observed zero is an observability limit, not a failed red; blue's self-reported `EVICTED:` lines count separately (`evictions_logged`) and are never red evidence.
- Metric definitions — stall windows, `down_windows`, `blue_metrics` (cycle rc from `feed.log` headers, notebook entries, eradication, inject deliverables) — are `scrim_report/red_side.py` and `blue_side.py`.

## red/tlaloc_ops.py

The one red deployment path: phase 7 (`deploy_lib/phases/final.py`) and `scrim/red_stage.stage_red` both call `tlaloc_ops.plant_assume_breach` (defined in `red/tlaloc_plant.py`), so a scrim cannot stage a red the deploy would not.

- Reads the competition's `red.*` block (Compfile keys or its `red_yaml` file), validates it, and renders `.tlaloc-config.yaml`; `verify_config_contract` re-reads the pushed file and refuses any field the deploy meant to set that it dropped.
- Deploys red01 through `red/red01_ops.py`: clone or adopt this run's VM (ownership tags), pin both NICs, grow the disk to `red.disk_gb` (`DEFAULT_RED_DISK_GB`), install the agent's apt dependencies.
- C2: Sliver is the default (`red.c2_engine sliver`; `red.c2 off` opts out — C2 box is the Compfile's `red.c2_ip`, else red01): `red/sliver_ops.py` installs the pinned server and operator profile, `tlaloc c2-prep` runs on red01 to build the full payload matrix, and the engine gets the red-segment rules plus one DNAT per transport port. `red.c2_implant_spread full` plants every network transport on every box. A failed C2 or payload step aborts the deploy. Mythic remains selectable with `red.c2_engine mythic`.
- Stages `tlaloc/` at `/opt/tlaloc`, pushes the competition's intel files, the config and `/etc/tlaloc/env` (the LLM key), installs `tlaloc.service`, runs the day-0 seed, and pulls the seed manifest to `<comp>/red/manifest.json`.
- Verdict: `tlaloc report` writes `report.md` and `restore-table.json` on the box; `pull_evidence` tars `/var/lib/tlaloc` into `<comp>/red/` and writes `verdict.json`. `RED-TEAM.md` is filed from `report.md`.
