# ROE: bounds as data

Every bound is a config/Compfile value; nothing about the rules of engagement is
hardcoded in a module.

## Where the values come from

`DEFAULTS (config.py)` < `config.yaml` < env allow-map (`TLALOC_*`) < Compfile `red.*` (the ROE authority,
merged last). Compfile lines are `key value` with a `red_yaml` pointer for a nested block; lines apply in file
order (put `red_yaml` first so dotted keys win). `validate_config()` runs at load and at every Compfile merge (deploy.md).

## The block

The canonical annotated block is [`config.example.yaml`](../config.example.yaml) (mirrors `config.DEFAULTS`; a Compfile
overrides per key): `assume_breach`, `depth`, `duration_min` (the event clock), `ladder`, `opening_takedown_min`, `caps`, `windows`, `budget`.

## Semantics

- **Times are `at_pct` of the event**; `at_min` is converted against this event's
  `duration_min` at validation, written back — a 7-hour packet ladder survives a 90-minute
  scrim.
- **The ladder supersedes the grace window**: `impact_started()` = the tier allows a
  non-recon mechanism (in `observe`, after `opening_takedown_min`); ladder off →
  `caps.grace_min`.
- **`modes` is the authority for takedown mechanisms** (`stop`, `stop_mask`, `stop_rename`,
  `stop_break_config`, `stop_rename_config`): `policy.allowed_impact_modes()` feeds
  `takedown.check()`; above the tier is a `PolicyError`. `block_port` is NOT mode-gated.
- **The takedown gate is per target service**: a service is eligible only when the scoreboard
  shows it UP for at least 3 consecutive rounds (`MIN_UP_ROUNDS`) and red has not taken it down
  inside its last 3 rounds — no team-level cap, standing floor, breadth or other-service check.
  **`boxes_per_team` is tier metadata** (the escalation digest); it does not limit takedowns.
- **`pause_after_restore_min`** shifts the ladder clock back on a recent blue restore — the mercy rule, stateless.
- **The unrecoverable family** (`block_port`, `rotate_credlist`, `lockout`) is gated by
  `policy.unrecoverable_unlocked()`: an `unrecoverable` tier, the second half
  (`progress >= 0.5`), or a final window (`endgame_teardown`/`burn_down`).
- **Caps are legacy config**: `max_down`, `min_standing`, `impact_cap_per_team` and `grace_min`
  are still accepted and validated (the deploy refuses an OMITTED `max_down` /
  `impact_cap_per_team`) so existing Compfiles load, but only `grace_min` — the opening discovery
  window when the ladder is off — has policy effect; the per-service rule above replaced the
  team-level gates.
- **Windows** are minutes before the end: `endgame_teardown` = the final window (pacing gates
  SUSPENDED — every mechanism legal, faster cadence); `burn_down` = the destructive sweep
  (default 10 min — every up scored service and scored port attempted with the strongest
  unlocked mechanism, ignoring the 3-round rule and retry caps); `lockout` = when the
  `lockout` effect is legal.
- **`budget`** bounds extra pressure actions per cycle and LLM improvisation; in `burn_down`
  the cycle's pressure budget rises to every remaining scored-service/port candidate.

