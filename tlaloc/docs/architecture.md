# Architecture

```
tezcatlipoca (engine + dashboard + competitions repo): plan ── deploy ── run ── verdict ── destroy
│  phase 7: stage red01, red segment, engine rules + C2 DNAT (30s re-assert)
│  phase 8: deploy implants (the seed) + start the loop (red01)
│  └─ restore table + evidence; tlaloc report/verdict pulled from red01
│  Compfile: red.{assume_breach, depth, duration_min, ladder, caps, windows, budget, clef_url, c2_*}
├── nakon (facts) · Sliver C2 (default; legacy Mythic) · decision model (POST /v1/systemone)
```

No engine selector, no fallback. Deploy sequence: [deploy.md](deploy.md).

## Runtime on red01

One systemd unit running `python3 -m tlaloc run`, state in `/var/lib/tlaloc/`, config at `/etc/tlaloc/config.yaml`
(pushed; it must carry every field in `cli.CONFIG_CONTRACT` or the feature is dead on the VM — `tlaloc verify-config`
diffs it). tlaloc talks to Quotient (read-only), the C2 (Sliver gRPC; legacy Mythic HTTPS), clef (HTTPS) and SSH
(team boxes) — never Proxmox, the engine's Docker, or the dashboard.

## The pieces and what each owns

| module | owns | must not |
|---|---|---|
| `policy.py` | event clock, ladder, caps, windows; candidate list + score; question bundle | execute anything, or call a model |
| `decide.py` | clef client + breaker, confidence gate, arbiter, decision log, replay | invent a candidate; open a gate |
| `llm.py` | command authoring, arbitration, narrative | decide; return `reasoning_content` as prose |
| `sensors.py` | scoreboard mirror, DOWN→UP restore detection | write to the scoreboard |
| `seed.py` | the assume-breach stage (full/light/off), per-box record, `red/manifest.json` | bypass the gate or the registry |
| `run.py` | the loop, cadence, breakers, host guard, report invocation | hold doctrine (registry + config) |
| `effects/` | one capability per module, its preconditions, its undo recipe | call gate primitives; `ok=True` for a give-up |
| `exec/` | the single transport, the single gate, the Windows idioms | decide anything; hold state |
| `intel/` | facts (nakon) and the blind fallback | hand-maintain what nakon knows |
| `state/` | World + the compact digest | merge concurrent writers (flock, reload-then-mutate) |
| `c2/` | the C2 clients (Sliver, legacy Mythic), callback evidence, payload planting | build payloads mid-event |
| `report.py` | report, organizer secrets file, restore table | re-derive undo recipes (effects recorded them) |

## One cycle, end to end

Canonical order: [AGENTS.md](../AGENTS.md) § The loop; `run.py` `Loop.step` implements it, plus `blue_hunting`
every N cycles, a refused pick falling through, per-cycle `world.note_access` health, one `decision_result` per
cycle, cadence `decision_window_min` (+jitter) | `endgame_cycle_min` in the final window. At the end (or on halt)
`report.write_artifacts()` writes `report.md`, `report-secrets.md` (0600), `restore-table.json` (for `red-verdict`/destroy).
