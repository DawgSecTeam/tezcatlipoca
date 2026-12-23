# The decision layer

The decision model — named by `clef.model` in the pushed config, never a literal in the agent
(SystemOne-compatible, `POST /v1/systemone`) — answers **typed questions with probabilities**
in one forward pass; they are not guaranteed calibrated. It is the only non-deterministic input to a
cycle and can only choose between what `policy.candidates()` produced. Cycle: [architecture.md](architecture.md).

## The questions (the whole catalogue)

| id | type | when |
|---|---|---|
| `next_effect` | noul per action (keyed `A`, `B`, …) + a separate `HOLD` noul | every cycle |
| `pressure_count` | score 0–3 (zero/one/two/three) | every cycle (own call) |
| `escalate_now` | noul | every cycle (own call) |
| `command_intent` | choice: takedown/recon/persistence/benign | per LLM-authored command |
| `step_verified` | noul | per improvised one-shot |
| `blue_hunting` | noul | every `sensors.blue_hunting_every_n_cycles` |
| `access_method` | choice between live access paths | when more than one path remains |

Live `next_effect` bundles use the per-action noul shape (`action_noul_v1`); short keys map to
candidate ids in `meta.option_keys`.

Reading an answer: **`choice`** — argmax of `probabilities`, never the echoed label; an off-list choice falls through
to deterministic. **`score`** — expected value over levels. **`noul`** — one yes-probability; **use `p_yes` directly**
(0.3 is a confident no). **`HOLD`** is a separate noul: wins only when `p_hold >= theta` and `>=` every action's `p_yes`;
else the highest action at/above theta acts, else the degradation ladder runs.

`clef.theta` (default **0.60**, per-question via `clef.theta_by_question`); every call logs
`top_prob` — recalibration reads the log, never the rounded label. Above theta the answer acts
(after `policy.validate`); below, the degradation table applies.

| clef | arbiter | behavior |
|---|---|---|
| up | up | full chain (arbiter for unconfident high-stakes choices) |
| up | **off in scrims** | clef decides; below theta falls straight to deterministic |
| up | down | everything except command authoring (improvise degrades to `Result(False)`) |
| down | any | deterministic candidate #1, source=`deterministic`, reason logged |

The scrim harness disables the LLM arbiter unless `--enable-red-llm`; `clef.failure_threshold`
failures (default 3) trigger a `clef.cooldown_sec` cooldown (default 120s).

Access health: each cycle the loop persists the result against the foothold (`world.note_access`). A password-SSH
failure marks `access.ssh=failed`; the next candidate rides the live C2 channel and `takedown` runs the stop over
C2 tasking. `access_method` is a clef choice when multiple paths remain; its answer sets `access.preferred`.

## Batch budget and replay

The request must fit the model's batch; `clef.max_request_tokens` defaults to **16384** — an
endpoint may enforce a lower physical batch, named in its rejection.
`Decider.compose()` builds the question bundle first, gives the digest the remainder (minus a
24-token margin, capped at `DIGEST_BUDGET_CEILING` = 8192), sized with the conservative
`TOKENS_PER_CHAR` (0.7); on overflow it retries once with the compact bundle (4 options) and a
smaller digest (floor `digest_minimal` — never ROE/phase/caps). An `input (N tokens) is too large`
rejection becomes `learned_ratio` (which then wins); the request is recomposed **once** — never a
loop. If nothing fits, `ClefError` degrades the chain deterministically, logged as
`clef_bundle_over_budget` — never silently truncated. An uncertain `pressure_count` falls back to
**0**. Replay: `tests/test_decide.py` stubs clef and asserts the outcome
(`clef` / `llm_arbiter` / `deterministic`).

## The LLM's only jobs

Author one command (+ verification) for `improvise`; arbitrate an unconfident high-stakes choice bounded to the
list; write the after-action narrative. `llm.chat()` returns `content` only — `reasoning_content` stays on the side
(`self.last_reasoning`) and never becomes prose. A read timeout is terminal; no retry.
