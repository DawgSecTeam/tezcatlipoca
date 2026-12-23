# Rehearsal gates — numeric pass/fail for a scrim

What a dress rehearsal must hit before the practice counts as ready. `scrim-report.py` evaluates these mechanically and prints the verdict in
`INTERACTION.md`.

**The thresholds live in code, not here**: `scrim_report/gate_table.py`'s `GATES`, with per-run overrides through `evaluate(thresholds=, gates=)` — a
competition's own shape (how many services are scored, whether SSH is pinned) retunes them, which is why this doc quotes no numbers. What a threshold
cannot express is what a gate means and when it lies.

**Tune these numbers after the first rehearsal with them in place, not before.** A gate nobody has failed yet is a guess.

## The one-line rule

The interaction score — `restorations + red restore-reactions + evictions + injects + eradication` — is the number the whole harness exists to move.
**A run that scores 0 is a failed run no matter how good red's kill log looks.** The competition only becomes real when blue's actions change what red
does next and vice versa.

## What each gate means

**Red** (`GATES["red"]`): `takedowns` — sustained pressure across the window, not one sweep; service stops only, since `block_port` is firewall tamper
and counts under `distinct_tactics`. Capped at one per scored service the lineup affords: a hardcoded count above that is passable only through
re-kills, which need blue to restore first. `min_team_takedowns` — balance: the least-pressured team must still feel at least half a fair split of the
pressure red actually applied (derived per run from the takedown total and the fielded teams; the static 1 covers small runs) — an aggregate alone can
pass every red gate even when one team absorbs almost all takedowns. `restore_reactions` — red punishing blue's restores, the tug-of-war itself.
`distinct_tactics` — breadth: masking, firewall tamper, credential rotation, persistence. `windows_footholds` — the DC is the CCDC heart.
`max_simultaneous_down` — depth, floored by the two-standing-services rule and capped at what red may legitimately take down: SSH is red's own access
path and never a target. `stalls` — an idle gap of ten minutes or more (`STALL_SEC`), opening included: red attacks within minutes of T0.

**Blue** (`GATES["blue"]`): `cycles_rc0` — completed agent cycles per team, a cadence floor and not a target: a cycle carrying real incident work
costs 20–30 min wall clock, and teams sharing one (endpoint, model) serialise on one LLM lock, so a short scrim affords about one per team unless they
are spread across distinct models (which run concurrently). `restorations` — blue answering red's takedowns. `injects` — the paperwork layer, real
points, counted only for injects whose window opened inside the run. `notebook_entries` — working memory, not a write-only diary. `timeouts` — cycles
cut at the per-cycle cap (`TEZ_CYCLE_TIMEOUT`, default 600 s, `scrim/core.py`), and only those: a cycle the event window cut is reported separately as
`window_cuts` and does not gate, because the window ending is not evidence blue is slow. A cap cut means the cycle needed longer than its scope —
raise the cap, or give that team another endpoint (`--blue2-base-url`) — and `cycles_rc0` still fails a run that never completed a cycle.

`TEZ_CYCLE_TIMEOUT` and the event window are two different budgets, and the launch line states which one a failed run exhausted: `INTERACTION.md`
carries both counts.

`evictions` is deliberately not a gate: red's health checks only see SSH-class footholds, so a zero is an observability limit rather than a failed
red. Blue's self-reported `EVICTED:` lines count separately as blue activity, never as red evidence. Time-to-restore is reported against
`RESTORE_TTR_GATE_MIN` but does not gate the run on its own.

Per-team LLM endpoints are opt-in and per-team (`--blue2-base-url`/`--blue2-model` only; every other team shares the default). Blue serialises on one
lock per (endpoint, model): two teams on the same gateway host but DIFFERENT models run concurrently, while the same model on one URL still queues.
Spreading teams across models therefore splits load rather than adding it.

A gate whose underlying data the run dir lacks prints `n/a` and does not fail the run — everything scoreboard-derived needs `scoreboard-state.jsonl` —
so the honest red-side numbers carry the verdict.
