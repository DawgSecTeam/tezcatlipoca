# Rehearsal gates — what a scrim must hit

The gate set, thresholds and comparators are `scrim_report/gate_table.py` (`GATES`); that table is
the definition and `scrim-report.py` evaluates it into `INTERACTION.md`. Nothing here duplicates it.

## The rule the harness exists to enforce

The interaction score — `restorations + red restore-reactions + evictions + injects + eradication` —
is what the whole harness moves. **A run that scores 0 is a failed run no matter how good red's kill
log looks**: the competition is only real when blue's actions change what red does next and back.

## Reading the verdict

- `n/a` means the run dir lacks the data behind a gate (anything scoreboard-derived needs
  `scoreboard-state.jsonl`). It does not fail a run; the red-side numbers carry the verdict.
- Blue's gates are cadence-bound by the club's single shared LLM endpoint: the two teams serialise on
  one lock per base URL, so blue's thresholds track one endpoint's throughput, not two teams' intent.
  Per-team endpoints were considered and declined — the lock stays, so the cadence does not change.
- `restorations` has never been measured non-zero: red has had no footholds to remove
  (`known-issues.md`), so its threshold is a floor chosen to stay red-failing, not evidence about
  blue. Do not lower it to get a green — that launders the seed defect.

## What the gates mean (thresholds are in code, meaning is not)

- **Stalls == 0** counts the opening too: red is expected to act within minutes of T0, so a quiet
  first ten minutes fails the gate even if the rest of the run is busy.
- **Max simultaneous down** is judged against red's own concurrent-takedown pacing cap, not a fixed
  number — the floor it protects is that two of a team's services stay standing.
- **Evictions** comes from red's own health-check tally: it means blue actively removed red's access,
  not that an implant went quiet.
- **Distinct tactics** is breadth, not volume: pressure spread across service tampering, firewall
  change, credential rotation and persistence, rather than the same takedown repeatedly.
- Blue's red-side counterpart was never recalibrated because those campaigns give no measured
  endpoint-side bound on red's behaviour.

## Tuning

Change a threshold in `gate_table.py`, and only after a rehearsal has actually failed it. A gate
nobody has failed yet is a guess.
