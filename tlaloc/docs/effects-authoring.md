# Authoring an effect

An effect is one module in `tlaloc/effects/`, one class, one registry entry. Read `effects/base.py` (the
contract) and `effects/__init__.py` (the `execute()` template) first — they are the law. Adding one also means
adding the module to `effects.MODULES` and a dry-run sample to `tests/test_effects.py::test_every_registered_effect_survives_dry_run`.

## The shape

Subclass `Effect` and decorate with `@register`: set `id` (snake_case, = module name), `name`, `description`
(fed to the arbiters), `params` (typed specs; `freeform` text is linted by the gate), `tags`, `needs`
(`foothold`/`root`/`c2`/`os` preconditions); implement `check()` (call `super().check()`; raise `PolicyError`
for a bounded-by-ROE no) and `run()` (return a `Result`). References: `recon.py`, `takedown.py`.

## Hard rules

1. **`run()` never touches the gate** — the template runs kill switch, `ensure_target`, lint and
   `check()` first. (`ctx.gate.ensure_retries` allowed.)
2. **`ok=True` means the objective was met** — every give-up returns `ok=False` with a
   detail; the seed records plants from that flag.
3. **Attribution is code-side** — a takedown sets `Result.impact`; the template writes the
   ledger row.
4. **Every recoverable mutation carries its undo** — `Result.restore`; MOVE/COPY, never
   `rm`/truncate; `secrets` only into the 0600 organizer artifact.
5. **Record plants from the install**, never gated on a C2 check-in — return
   `Result.artifacts`.
6. **Use the foothold's credentials** via `ctx.ssh`; `root_cmd(cmd, fh)` for root — order
   `(command, foothold)`.
7. **Dry-run safe** — `run()` is not called under `ctx.dry_run`.

Tags: `access | c2 | pressure | persistence | endgame` (capability) AND `passive | impacty |
unrecoverable` (danger). `impacty` = can take a scored service down. `unrecoverable` = undo
needs the organizer; unlocked by an `unrecoverable` tier, the second half, or the final window.

## Where the pieces come from

Everything rides `ctx` (`ctx.py`): transport `ctx.ssh`, facts `ctx.intel`, state `ctx.world`, C2 client `ctx.c2`
(`None` when disabled — `needs={"c2": True}` is a clean rejection), bounds `ctx.policy` (`allowed_impact_modes()`,
`can_impact()`, `unrecoverable_unlocked()`, `ladder()`). Windows wrapping: `exec/winexec.py` only. Raise `PolicyError` from `check()`.

## Tests

`tests/helpers.py` gives `make_ctx()` (`FakeSSH`, `FakeC2`, temp `World`, `make_intel()`), one
scripted transport, no `object.__new__`. Per effect, assert the success path, the give-up
(`ok=False`), the ROE rejection as `PolicyError`, and the restore round-trip. Runner:
`python3 -m pytest tests/ -q` (testing.md).
