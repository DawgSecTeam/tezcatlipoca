### Student portal: unproven paths

A single-node two-team, four-box acceptance run (`portal-smoke`) proved health/login/scoping, the closed gate (`423`), cross-team refusal (`403`), four truly concurrent relays (each `101` + `RFB 003.008`), ACL removal/reapply across a real box rebuild, and full teardown revocation (the exact `tezcon-<comp>-<engine-run-id>@pve` user and its ACLs gone). A second one-box run (`tiny-portal-smoke`) proved the **gate-open** path: `open: True`, team gate `HTTP 200`, and the console relay. A third one-box run proved the **public Cloudflare path** with a quick tunnel (`trycloudflare.com`): tunnel healthz `200`, tunnel team login `200`, and a tunnel console relay `wss 101` + `RFB 003.008`. Still unproven: the deploy-side **named-tunnel start** (`TEZ_PORTAL_TUNNEL_TOKEN`/`TEZ_PORTAL_HOSTNAME`, including the ownership decision) because the token is absent, and multi-node (the field node was down). **Next action**: run with the event's tunnel token/hostname and a two-node range.

### A failed deploy's reclaim throws away the templates it built

The dashboard reclaims a failed deploy automatically (2026-11-08 directive), using a full
`destroy-competition.py`. On a practice run that means the goldens and engine template the
failed attempt already converted are destroyed too, so the retry rebuilds ~20 minutes of
templates — and it is what makes the new `resume_deploy` action useful only while the workspace
still exists (a failure with no VMs recorded, a cancelled run, a refused reclaim). A
`--teams-only` reclaim would clear exactly the poisoned vmids/bridges the directive exists to
clear (the team boxes, engine and bridges go; templates stay, and the next deploy re-adopts them
by their hash stamps). Not changed unilaterally: it alters a directive, not a defect.

### Box templates are per-node names; the competitions seed is drifted

The queue's competitions checkout carries uncommitted changes (2026-10-27) that drop the
`-fix` suffix from every box `template` (`base-ubuntu24.04-fix` -> `base-ubuntu24.04`, same for
`base-debian13-lite`). On the primary node the `-fix` templates do not exist, and run-c5c6b144 seeded
the un-suffixed names successfully; the secondary node is
documented as shipping `-fix` (exact per-node template inventories live in `infrastructure-status.md`). Reverting the checkout breaks the primary node; committing it
breaks the secondary node. Fix at the root: resolve each box's template per node (the way `red01`
resolves `proxmox.template_vm_id` by vmid), or give both nodes the same template names. Do
not blanket-revert or blanket-commit the drift.

### gcp provider: what remains open

The gcp backend runs the full eight-phase deploy for a mixed Linux + Windows range (engine
template, golden images with `--teams-only` cross-worktree adoption, team boxes, AD promotion and
plants, Sliver C2, the day-0 seed, prepared machine-image points with behavioural SSH
fingerprinting, injects), the prepared reset and its re-arm, per-team and orphan teardowns, and full
teardown verification.

Refused at preflight by NAME, never a silent half-deploy:

- **In-path firewalls** — pfSense cannot run on GCP at all; VyOS needs an imported appliance
  image tier, not the PVE clone path. Refusal names the box.
- **unmanaged appliance boxes** — same tier, no gcp path.
- **`engine-recovery` redeploy mode** — requires Proxmox linked-clone engine semantics; on GCP use `--mode prepared` or redeploy from a fresh worktree.

Still open on gcp:

- **portal consoles** — there is no VNC on GCP, so the portal's vncproxy tier has no gcp path.
  A browser-SSH console gateway is the pending design; `portal 1` ranges deploy on proxmox only.

Reset parity: every reset-shaped redeploy mode routes through the provider. A gcp machine image
restores by RECREATING the instance — `instances.insert` takes `sourceMachineImage` as an
INSTANCE-level field (inside a disk's `initializeParams` the API silently drops it and then
refuses the boot disk) — and the provider re-records the engine's and red01's re-assigned
public addresses (only the engine's recreate may write the engine field; red01 carries a
public address too). The mode refreshes the state document after the rollbacks, so the waits,
the held red01 and the write-back all use the new addresses. `--mode reset`'s ladder is
platform-complete: `tz-ready`/`tz-base` recreate through the provider and the third rung
recreates the box from its GOLDEN IMAGE with the deploy's own creator, then runs the same
post-`tz-base` convergence and re-takes the points. The health probe uses the platform's
channel (gcp Windows: the sshd its startup script installs; PVE: the guest agent).
`--mode prepared` resets the whole range — boxes, red01 and the engine — and holds red
afterwards; `--mode resync` re-sets passwords over ssh on gcp.

Every point is a reboot, and two gcp behaviours bite there:

- **The boot gate.** Taking a point stops the machine, and a multi-NIC guest then waits in
  `systemd-networkd-wait-online` (no timeout). netplan 1.1.2 — the image's — ignores
  `optional: true`, so the deploy's extra NICs stay required; the guard that works is the
  image's own: a `[Link] RequiredForOnline=no` drop-in for each deploy-written interface.
  Their static `/32` routes also need `on-link: true`, or networkd refuses a gateway outside
  every connected route and the link never reaches "configured".
- **The address.** A stop/start re-assigns the instance's EPHEMERAL external address on this
  project, so the engine's and red01's recorded public IPs go stale at every point. The deploy's
  provider re-reads them after the snapshot, and a resume reconciles them from the live
  instances before anything dials.

C2 callbacks on gcp: an implant dials the engine's team-side `.2`; the engine DNATs to red01
and, unlike proxmox, does NOT exempt the flow from SNAT. The reply cannot be steered back
through the engine — the fabric delivers subnet traffic directly and a custom route may not
override a subnet range ("hides the address space of the network") — so the engine SNATs the
callback to its own red address and red01's ingress admits `10.200.0.0/24`. The seed's
checked-in-channel gate therefore means "the C2 transport works": one box the red agent could
not escalate (a packet that breaks the box user's sudo is a real one) is reported, and only
fails the deploy when `red.c2_implant_spread full` asks for every box.

### gcp: instances.insert refuses the static regional-address attach on this project

Every reference shape of a real, RESERVED, PREMIUM external IPv4 address — the
www/compute-host full URLs the API itself returns, the relative form (which `subnetwork`
accepts), and the bare name — is refused by `instances.insert` with "The specified external IP
address … was not found in region 'us-central1'", against addresses the same project's list
confirms exist. Probed live 2026-11-06 with both a range reservation and a fresh short-named
one, full-URL subnets alongside (probe instances deleted; the reservations cleaned). Ephemeral
external IPv4 works on every instance unaided. The deploy therefore attaches the engine's
mgmt address as EPHEMERAL at create and records the realized IP in the state document — a
range never outlives its own instances, and a resume reuses the same engine. Revisit a static
pin only if the API starts accepting its own reservations.

### `local_python()`'s spawn contract lost its only test

`tests/infra/test_local_python_spawns.py` was deleted in the driver-test prune (b59dc9a) and
nothing else asserts the property it protected: a spawned driver child runs under
`common.utils.local_python()`, not the ambient `/usr/bin/python3`. The interpreter choice is
load-bearing — `scrim/staging.py` spawns `create-competition.py` with it, so a deps-less distro
python would fail the child at import — and nothing now notices if it regresses to a name check
or a bare `sys.executable`. **Next action**: restore one case asserting the spawned child's
`argv[0]` is `local_python()`, and a second asserting it is *not* silently rewritten when the
harness itself is a distro python.
### gcp: a range deploys 8/8 but its prepared `tz-base` snapshot degrades

Live 2026-12-06 (run-d5c80657, comp `ui-duo-clean`, 2 teams x 2 boxes): all eight phases
succeeded and the plant covered every machine, yet the prepared restore point recorded a
tolerated failure on each of the four team boxes —

    snapshot 'tz-base' failed: <box>: All 6 team box(es) failed to become SSH-reachable

— and `verify-competition.py` then FAILS on those five ledger entries (it passed every other
gate: logins, isolation, remote access, round loop, plant coverage). The boxes are demonstrably
up and reachable minutes later, because nakon plants them; so the reachability wait is wrong
about them at that moment, not the range. The engine build VM's own "never fully settled"
degradation came from the same run.

This is now VISIBLE because 0.5.0 stopped discarding `run_concurrent`'s snapshot results (it
raised the first failure instead); before that the same failures were silently dropped and the
deploy reported clean. **Next action**: capture the reachability wait's stderr (it discards it,
which is why this line cannot name a cause) and find out what the gcp gateway hop does between
the seed and the snapshot.

### gcp: verify/destroy through the dashboard need `platform` passed explicitly

The dashboard injects the per-run service-account key only when the *request* sets
`platform: "gcp"`; the range's own state document already records the platform, and every later
action "follows the run's own record" everywhere else. A verify submitted without it dies with
"gcp identity incomplete ... TEZ_GCP_CREDENTIALS_PATH". Dashboard-side fix, not this repo's:
default the platform from the range record for non-deploy actions.
