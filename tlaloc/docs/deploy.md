# Deploy: tezcatlipoca + tlaloc on red01

- **tezcatlipoca** owns the range: red01, red segment, engine red rules + C2 DNAT (30s re-assert), Sliver install, destroy, verdict capture.
- **tlaloc** owns decisions, effects, and restore knowledge for its changes.

## Compfile red block

Every competition stages tlaloc: no `red.engine` knob, no fallback. The Compfile's `red.*` block
is the ROE and the only red input the deploy reads:

```
red.assume_breach full      # full | light | off
red.depth 3                 # 0 access · 1 +escalate · 2 +channel · 3 +persistence
red.duration_min 150
red.windows.burn_down 10        # last-minutes destructive sweep (default 10)
red.caps.max_down 4             # legacy: still validated, no longer gates takedowns
red.caps.impact_cap_per_team 0  # legacy: still validated, no longer gates takedowns
red.clef_url http://203.0.113.30:8080   # required — deploy refuses without one
red.c2_engine sliver        # sliver (default) | mythic (legacy)
red.c2 off                  # opt out of the C2
red_yaml red.yaml           # nested block as YAML; lines apply in file order
```

Also recognized (key list: `red/tlaloc_config.py`; semantics: [roe.md](roe.md)): `red.caps.min_standing`,
`red.windows.*`, `red.budget.*`, `red.c2_implant_spread`, `red.c2_dns_domain`, `red.c2_ip`, `red.disk_gb`,
`red01_vmid`, `red01_ip`; Mythic only: `red.c2_url`, `red.c2_callback_port`.

`red/tlaloc_config.validate_red_block()` checks the block at deploy time; the deploy REFUSES to plant
red when invalid: bad `assume_breach`/`depth`, unsorted tiers or unknown mechanisms, `min_standing` < 1,
an **omitted** `caps.max_down` or `caps.impact_cap_per_team` (both must be set explicitly; 0 = no limit),
bad `c2_engine`/`c2_implant_spread` — a malformed ROE fails before T0. The legacy `caps.*` fields
still validate for compatibility but no longer gate takedowns; the gate is the target service's
own three-round uptime ([roe.md](roe.md)).

## Phase 7 — stage red (before the tz-ready snapshot)

`deploy_lib/phases/final.py` calls `red/tlaloc_plant.plant_assume_breach(ctx, start_loop=False,
deploy_implants_now=False)` — red is **staged, not deployed**: the tz-ready restore point must be a
built range nobody has compromised yet:

1. render `competitions/<id>/.tlaloc-config.yaml` from the red block;
2. provision red01 (`providers.*.red01_deploy`): clone on the run's reserved vmid, NICs pinned with
   netplan, disk grown to `red.disk_gb` (60G), ownership tags stamped — an occupied vmid is a refusal naming the owner;
3. install the C2 unless `red.c2 off`: Sliver (operator profile `/etc/tlaloc/sliver.cfg`) on red01 or
   `red.c2_ip`; legacy `mythic` via Gaia;
4. install the engine's red rules (`range-red-firewall.service` + `.timer`, 30s re-assert): the FORWARD
   trio always, and only with a C2 the per-team-gateway DNAT + nat ACCEPT;
5. stage the package to `/opt/tlaloc` (never pip-installed) + intel to `/var/lib/tlaloc/intel`; push
   config (0600) + C2/LLM env files (0600); verify the per-field contract (fetched back, diffed
   against `verify-config --print-contract`);
6. freeze the payload matrix (Sliver): `tlaloc c2-prep` runs ON red01 (reusing a frozen matrix when
   present) across every transport (`mtls`, `http`, `https`, `dns`, `wg`, `named-pipe`, `tcp-pivot`);
   manifest pulled to `competitions/<id>/red/payloads/`, listeners brought up — builds never run mid-event;
7. install `tlaloc.service` **disabled** — no implant, no seed.

Every failure aborts the deploy: a range with no red team is not a range.

## Phase 8 — arm at event start

`begin_red_after_delivery()` (honoring `--hold-start`, which leaves the range prepared-not-armed until
`competition-ops.py start`):

1. `deploy_implants`: re-assert the engine's red rules, verify the frozen matrix + listeners, then **seed**
   (`tlaloc seed --comp /var/lib/tlaloc/intel` on red01): access → escalation → C2 channel → persistence + one evasion
   touch per box at the configured depth. The manifest must prove ≥ 1 planted box; with a C2 and depth ≥ 2 the channels
   must check in (`c2_implant_spread full` requires every box). Then replay the account-file mode pass and wipe arming traces;
2. `start_director`: start `tlaloc.service` — the loop begins.

## red01 layout

Paths are the constants in `red/tlaloc_config.py`: package `/opt/tlaloc`, config `/etc/tlaloc/config.yaml` (0600,
pushed), optional `/etc/tlaloc/env` (`TLALOC_LLM_API_KEY`), `sliver.cfg` (Sliver mTLS), `c2.env` (legacy Mythic); state
in `/var/lib/tlaloc/` (fresh dir per competition): `intel/`, `world.json` (0600, schema+comp stamped), `events.jsonl`,
`KILL` (kill switch), `report.md`, `report-secrets.md` (0600), `restore-table.json`.

Manual control: `systemctl stop tlaloc` or `touch /var/lib/tlaloc/KILL`. Operator commands:
[README quickstart](../README.md#quickstart).

## Verdict and teardown

- **Evidence first.** `tlaloc_plant.destroy_tlaloc_red()` runs `tlaloc report` on red01, then pulls the evidence into
  `competitions/<id>/red/` (`report.md`, `report-secrets.md` 0600, `restore-table.json`, `world.json`, `events.jsonl`,
  seed `manifest.json`); `red/tlaloc_evidence.write_verdict()` derives `red/verdict.json`.
- **Coverage** (per scored pin, DOWN→UP proof) is the ENGINE's job — it reads the scoreboard, never the
  agent's report; tlaloc's verdict claims no coverage.
- **Teardown**: unit stopped, engine red rules removed, VM destroyed through the run's ownership tags;
  another run's vmid is refused, not deleted.

## Scrim checks

One scrim on a copy of a working competition proves the live path. Exit gates: pressure + adaptivity (decision log
`source` mix, impact ledger); zero guardrail incidents (`guardrail_halt` absent from `events.jsonl`); verdict + restore
table complete (every impact row has a restore row); the re-plant loop fired; C2 DNAT survives an engine Docker restart (30s timer).
