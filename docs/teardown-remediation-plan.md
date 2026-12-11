# Teardown remediation plan

Work list for the recurring teardown defects on the live dashboard deployment. Evidence comes
from that deployment's own run records and logs plus the estate's live VM/bridge listing (host
facts live in `infrastructure-status.md`). Delete this doc when every item is closed; anything
still open at hand-off belongs in [known-issues.md](known-issues.md).

Status: items 1-4 **fixed** (engine `fix/teardown-root-causes`, dashboard
`fix/teardown-recovery`, offline suites green); item 5 **open** — it is estate reclaim, not code.
Ordered by damage.

## 1. [done] `red01` is outside the estate inventory, so a warned `RedStep` wedges the golden tier

*Symptom.* A `destroy` reports `[red01] warned — NameError: name '_default_runner' is not
defined — continuing`, then the estate tier fails with `Proxmox task … qmdestroy … failed: base
volume '…' is still in use by linked clones`, aborts, and leaves the engine and red01 running
with `red01 is STILL PRESENT`.

*Evidence.* `red/tlaloc_plant.py` uses `_default_runner` at the `destroy_tlaloc_red` head and in
the mythic payload-freeze path but never imports it (`git log -S_default_runner` dates the
introduction). Every teardown that recorded a red01 since that commit logged the NameError;
the teardowns before it logged `[red01] ok — destroyed red01 vmid N`. Reproduced against the
current tree: `destroy_tlaloc_red(dir, ownership=None)` raises `NameError` before any destroy.

*Root cause, two layers.*

1. The missing import: the destructive path raised before it touched the API.
2. `red01` is a **linked clone of a golden** but is recorded only in
   `EstateState.section("red")`, never as a `resources` row (`red/red01_ops.py` `record_identity`).
   `estate/destroy.py` therefore never destroys it, and `_CLONE_KINDS["golden"]` cannot see it, so
   the golden tier tries to destroy a base whose clone is still alive. The whole estate pass
   depends on one step that is free to fail.

*Fix.*

- import `_default_runner` in `red/tlaloc_plant.py`; same for the mythic prep call site.
- record red01 as a `red` resource row (node, name, vmid, ownership tags) in
  `red01_ops.record_identity`, next to the `red` section it already writes.
- add a `("red",)` tier to `estate/destroy.py::TIERS` **before** `golden`, and `"red"` to
  `_CLONE_KINDS["golden"]`, so a standing red01 makes the golden tier *skip* (recorded, retried)
  instead of hard-failing on a base-volume refusal. `RedStep` keeps its own job — verdict capture,
  unit stop, occupancy proof.
- honour `--keep-red` in the estate pass: `providers/proxmox/pipeline.py::destroy_estate`
  currently drops its `keep_red` argument, so the flag cannot exclude the new tier.

*Proof.* Offline: a unit test that a stranded red01 row is destroyed before its golden and that
`keep_red` leaves it; the NameError path exercised with `runner=None`.

## 2. [done] A teardown of a workspace that never built anything REFUSES, and the range pins a live board card forever

*Symptom.* A deploy that died at node selection (no `teams.json`, no `boxes.json`, no run id)
leaves a range that reads `teardown_failed` and `live: true` indefinitely; every retry is refused
with `this one never held one`, so nothing can clear it and the scoring poller keeps dialling a
range that never existed.

*Evidence.* Two destroys of one such range, both `REFUSED — saw … has no teams.json; expected the
teams.json + boxes.json a deploy generates once its range is built; remedy: destroy the workspace
that owns the range; this one never held one`, the deploy in between `failed` with no VMs
recorded. `dashboard/ranges.py` derives `teardown_failed` from "a destroy ran and none succeeded"
and reports it as `live`.

*Root cause.* `destroy-competition.py` refuses when `teams.json`/`boxes.json` are missing **and**
the estate document has no run id — a correct guard against tearing down someone else's range,
but the wrong *answer* for a teardown: this workspace provably holds nothing of this run's.

*Fix.* When the workspace has no generated config, no run id **and** no recorded resource, the
destroy is a successful no-op: say so, release the run's slot reservations, exit 0. Every other
missing-config case keeps today's behaviour (tear down by recorded resources and tags).

*Proof.* Offline CLI test: exit 0, no API mutation, reservations released.

## 3. [done] An orphaned run's reservations block every later deploy, and the message blames a deploy that is not running

*Symptom.* After a dashboard service restart, `preflight refused: vmid collisions: […]; bridge
collisions: [<bridge>] — another deploy running on this host reserved them: …/runs/<run>/comp
(<engine run id>)` — while no deploy is running. Deploys of that competition fail until the dead run's
workspace is destroyed or the 6 h TTL expires.

*Evidence.* Three deploys and two destroys closed as `orphaned: no worker after service restart`;
their reclaim was skipped (`[dashboard] reclaim skipped: workspace records no VMs`) although the
runs had already claimed vmids and bridges; ten minutes later two retries were refused naming
those very run ids; the destroys at the end of the same hour (which call `reservations.release`)
cleared it.

*Root cause.* (a) `_auto_reclaim` submits nothing when the workspace records no VMs, so nothing
releases the ledger; (b) `infra/reservations.py` keeps an entry for `TTL` regardless of whether
its holder still exists, and the conflict message asserts a live deploy.

*Fix.*

- record the claiming pid in the ledger and treat an entry whose pid is gone as stale at conflict
  time (don't wait for the TTL, don't inherit its claim).
- the dashboard's `_auto_reclaim` always submits the reclaim destroy, including for a workspace
  that records no VMs — § 2 makes that a clean no-op that also releases the ledger.

*Proof.* Offline: a ledger entry with a dead pid does not refuse; a live pid still does.

## 4. [done] A destroy interrupted mid-teardown is never re-queued

*Symptom.* Two destroys were killed by a service restart at 23:00 and simply marked failed; the
range stayed un-retired with its tiers half-destroyed until someone re-ran it by hand the next
day.

*Fix.* `reconcile_orphans` re-queues a `destroy` (it is idempotent and journal-resumable) instead
of only recording the failure, and leaves deploy/scrim to the existing reclaim path.

*Proof.* Offline unit test of the reconciler.

## 5. Estate debris that no queue record reaches

*Symptom.* Bridges and running VMs from runs the live store has no record of; one of those
bridges refused a fresh deploy of the same competition (`collides with VMs/bridges already on
node …: bridge <name>`). The standing rule says a bridge "carries no tags, so it can never be
attributed" — that is no longer true: the bridge comment written at create time
(`tezcatlipoca comp-… run-…`) is a durable attribution, and `estate/destroy.py` already sweeps
unrecorded bridges by it.

*Fix.* Not code: reclaim the orphaned ranges with
`destroy-competition.py --orphan-comp <comp> --orphan-run <run-tag>` (bridge and VM ownership both
come from that pair), then correct the "cannot be attributed" claim where it is documented.

*Proof.* Post-reclaim: no VM or bridge on the node carries those comp/run tags.

*State.* The unattached pair of bridges (a run with no VMs anywhere) is reclaimed and verified
gone; every other run's bridges were reported and left. Still open, needs an operator decision:
the stopped-template sets (kept-by-design caches, reclaimed by a full teardown of that
competition), the whole `comp-scrim-one-light` set that nothing owns, and one set that must be
left alone because it backs a range the queue still reads as live. See
[known-issues.md](known-issues.md).

## Order of work

1 → 2 → 3 → 4 (code, in that order; 1 is the destructive-path bug, 2 and 3 are what made the last
few rounds collide), then 5 (estate reclaim, needs the operator's go-ahead), then delete this doc.
