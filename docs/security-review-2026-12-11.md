# Security and resilience review — 2026-12-11

Status: **pre-event review complete; remediation merged on branch
`fix/security-assessment-2026-12-11`.** This page is the tracked, identifier-free summary. The full
working report (with live identifiers, raw evidence and per-finding detail) is intentionally
untracked; ask the maintainer if you need it.

## Scope and method

Structured review of `tezcatlipoca` plus its companion CLIs, the red stack (`red/`, `tlaloc/`) and
the sibling dashboard, run against an isolated, sacrificial testbed — never a production range.
Coverage was a component × control-class matrix (authn, authz, injection, secrets, isolation,
config, state consistency, availability, lifecycle/blast radius, integrity) crossed with seven
attacker roles (unauthenticated peer, competitor, red, operator, internal service, co-tenant,
competition-author). Work proceeded in bounded waves of independent probes with a single-writer
evidence board; every claim required a baseline-vs-test differential, a sanitized excerpt and a
local evidence reference before it was promoted to `confirmed`. Adversarial verification passes
re-graded the wave outputs (several claims were narrowed or rejected). The dynamic half used a
disposable container as a fake provider host: intentional sabotage of the driver's own inputs, not
probing any live estate.

Resulting ledger: **99 confirmed findings** (0 critical, 4 high, 10 medium-high, 43 medium,
28 low-medium, 14 low), 3 rejected during verification, 1 blocked on a durability instrument, and
one meta finding about the review itself. No finding was accepted from a static read alone.

## What was fixed (merged)

1. **Competition-author boundary.** One validator now runs on Compfile/boxes/packet inputs at the
   deploy boundary **and** in `--plan-only`, so a hostile competition cannot reach a shell, a
   remote command, a state document, or a GCE metadata value. Every remote sink quotes its input.
   The in-path firewall seed is trusted only when byte-identical to the supported factory export.
2. **Tenant isolation.** The engine and jumps drop team→team, team→management-LAN and
   team→tailnet forwarding, a strict reverse-path rule drops spoofed sources, the engine's own
   service surface is an explicit ingress chain, and red01 carries a host ingress policy. All of it
   is re-asserted on a timer and asserted by the watchdog. GCP firewall rules are port-scoped and a
   world-open operator ingress is refused.
3. **Channel authentication.** The Proxmox API and console WebSocket both require a certificate pin
   or CA; a changed SSH host key is a hard failure instead of a silent re-pin; the remote-access
   overlay requires a pinned host key and no longer puts its password in argv.
4. **Integrity, freeze, lifecycle, teardown, state.** Template stamps hash transitively over the
   callables and script text that shape a disk. A freeze requires the complete gate set, names any
   missing gate, and has no waiver. Red is held and proven before the engine freezes or the event
   ends; a finished event cannot be resumed; event windows anchor to a persisted start time.
   Teardown matches clone markers exactly, fails its clean verdict on marker-only or bridge
   leftovers, scopes to the deploy's recorded nodes, and refuses to reclaim a frozen run. State
   writes are lock-serialized and merged, fsynced, and mode-safe; config coercion is strict;
   a declined deploy releases its locks and reservations; a foreign-pipeline state document is
   refused even on a fresh deploy.
5. **Hardening.** Staged secrets and engine payloads no longer travel through host argv or
   world-readable files; the deploy banner is redactable for captured runs; nakon bundles are
   root-only and hash-verified; evidence staging is cleaned; the portal mounts only a generated
   team/admin auth file; scrim refuses to run against a live event and fails closed on model
   preflight; the red stack's destructive-command lint catches interpreter/pipe indirection and its
   ROE floors fail closed; GCP Windows guests get least-privilege scopes; ownerless volume GC needs
   an occupancy proof. The dashboard gained fail-closed auth, path containment, submitter
   attribution, a token-reuse guard on node endpoints, run-parameter validation, redacted
   console output, 0600 run state, orphan worktree/token cleanup, resumable reconciliation, and
   replayable event streams that close on a terminal run.

Every fix has offline regression tests; the two full suites and the red-agent suite are green.
The dashboard's suite is green in its own tree.

## Verification

- Static suites: all offline and deterministic (`pytest tests/`, `pytest tlaloc/tests`).
- Dynamic differentials: the testbed reproductions of the highest-risk defects (author input
  injection, template-hash coverage, comp-dir symlink escape, state-file mode regression, config
  fail-closed, decline residue, import-order defect) no longer reproduce on the fixed branch; the
  lifecycle repair path is verified by unit regressions only (its dynamic stand-in was lost with the
  testbed's scratch space and recorded as inconclusive, not as a pass).
- Limits: no live Proxmox/GCP/Quotient/red01 estate was used, so TLS handshakes, live firewall
  counters, IAM and the freeze/end flows against a real engine are covered by code-level tests and
  must be re-checked on the first staging run. Filesystem durability under power loss remains
  unproven (no crash-injection instrument); see `docs/known-issues.md`.

## Residual risks and follow-ups

- Competitive-author trust is scoped, not removed: a competition author can still define a range
  whose contents are hostile to participants by design. Review competition definitions before an
  event.
- Remote-access participant scoping remains single-layer (overlay ACL). A participant who defeats
  the overlay could reach the engine's management address; the engine's own rules are the second
  layer.
- Packet nested-key typos at the `services`/`injects`/`schedule` levels are still accepted
  (`docs/known-issues.md`).
- GCP IAM blast radius and the portal staging acceptance run remain operator actions.
