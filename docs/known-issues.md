### A PVE `/qemu` listing 500s when a VM's config vanishes mid-list

`run30`'s teardown destroyed 1531 (`133-splunk01`), and a listing issued while that destroy ran
answered `500 Configuration file 'nodes/proxmox/qemu-server/1531.conf' does not exist`, which
aborted the estate step after 30 of 34 resources were gone. `qm list` and every later listing
were healthy, so nothing is wrong with the estate: PVE reads each VM's config while building the
list, and a conf removed between two entries breaks the response. The destroy path already
treats a *config read* on a vanished VM as "already gone" (`_vm_config_or_none`); the list call
itself has no such retry, and neither `teardown/machinery.py` nor `teardown/team_ops.py` nor
`providers/proxmox/pipeline.py` wraps it. A single retry on that 500 would close it; re-running
the destroy works because the conf is gone by then (it took a second round-trip here).

### The harness loses the engine API mid-event and captures an empty scoreboard

`run30`'s scoreboard snapshots stop at T+161 (`/api/teams` came back with an empty body —
`ValueError: /api/teams is not JSON: ''`) and never resume, while the engine itself stayed
healthy and kept scoring to T+240 (round 457, service checks passing). The final capture at
T+246 is therefore empty (`final-scoreboard.json` with `capture_incomplete`), so the second half
of the event has no scoreboard evidence. The empty body is unexplained: the engine answers from
inside its own guest, and the harness reaches it over the tailscale subnet route that stayed up
for red01 pulls throughout. The monitor's success line no longer hides a gap (`b0f7636`), which
is what made this visible at all; the cause of the empty response is still open.

### Red's evidence tar cannot finish inside its 300 s cap

Teardown's verdict capture tars `/var/lib/tlaloc` off red01 with a 300 s cap. After a c2-prep
the matrix sits there in full — `run30`'s was ~5 GB of implants — so the capture times out, warns
"the box still holds it", and the verdict archive is lost for exactly the runs worth reading.
Either the cap or the archive's contents has to change; the manifest and verdict files are what
the report needs, not the binaries.

### One box's cloud-init can finish in error without naming why

`run-09adee3d` (maccdc-r-2026, 2 teams) waited out cloud-init on eight Linux boxes: seven
reported done and 192.168.132.32 reported `status: error` while the rest of its build — auth,
DNS, apt prep, plants — succeeded. Bare `cloud-init status` says only "status: error", so the
failing module was unknowable after the box was reclaimed. The error path now records
`cloud-init status --long` (the module list at the end of its output) in the `degradations`
entry and in the deploy log, so the next occurrence is diagnosable; `verify-competition` still
reports any degradation as a FAIL, which is a signal to read, not a blocker.

### Teardown debris the run queue cannot reach

Ranges outlive the runs that built them when those runs are not in the live queue's store (a
manual run, another session, a workspace that was archived away). No range record resolves to
them, so no destroy walks them, and a bridge of that set refuses the next deploy of the same
competition ("collides with VMs/bridges already on node …"). They are identifiable — the bridge
comment and the VMs' tags name the comp and run — and reclaimable with
`destroy-competition.py --orphan-comp <comp> --orphan-run <run-tag>`, which is exact: it takes
only that run's VMs and only the bridges whose comment names it, and reports every near miss.

One set is left, pending a decision on whether it is forgotten weight or someone's range:
`comp-scrim-one-light` `run-166a1729` — engine and red01 running, six team boxes running, three
stopped goldens, a stopped engine template, three bridges. A second set,
`comp-sliver-practice-4box` `run-0f6aa2d3`, must NOT be reclaimed: its engine is the one the
live queue's range verifies against.

### A live range's recorded per-box tags can disagree with the node

A live range's workspace recorded one engine run id for its team boxes while the VMs themselves
carry another (an adoption/re-stamp between attempts). The workspace's own ownership run id is
what a destroy matches, so this may be a stale record rather than a mismatch — but it is unproven
either way, and the difference is "tears the range down" versus "reports clean while the VMs keep
running". Read the workspace's `estate-state.json` before assuming the destroy covers it.

### Packet nested-key typos are still accepted

The packet compiler now rejects unknown keys at the profile, `event`, `domain`, `credentials` and
`boxes` levels, but the nested `services[]`, `injects[]`, `schedule[]`, `scoring.weights` and
`packet.source/omissions` maps keep their existing open schemas (catalog-defined var names and
username keys are genuinely open). A typo such as `services[].dispay` is therefore still silently
ignored. Raise those schemas deliberately when the catalog var surface is known.

### Student portal staging

The named Cloudflare hostname and a two-node Proxmox range still need a staging
acceptance run. See [public student access](portal.md#public-student-access).

### Proxmox template names need live acceptance

The two legacy name pairs resolve on each node as described in [Template copies](multi-node.md#template-copies).
A two-node deployment still needs to confirm each node builds from its own base template and
that the dashboard can seed from the tracked competition definitions without the local edits.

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
confirms exist. Ephemeral
external IPv4 works on every instance unaided. The deploy therefore attaches the engine's
mgmt address as EPHEMERAL at create and records the realized IP in the state document — a
range never outlives its own instances, and a resume reuses the same engine. Revisit a static
pin only if the API starts accepting its own reservations.

### GCP engine build readiness and snapshot acceptance

Live acceptance still needs to confirm that the engine's cloud-init and package checks pass over
direct SSH (without `engine build VM never fully settled` timeouts) and every `tz-base` image
completes its post-restart probe without false post-snapshot SSH failures.

### red01's in-band address selection cannot succeed on the shared realm node

`select_red_ip` selects nothing unless every running guest's management address is verifiable, and
the realm node runs five co-tenant appliances that expose none (vyos, vyos-2, wr-3-wrt,
REALWINDOWS, Themis-vyos). The refusal is correct — a guessed address could land on another
tenant — but it arrives in phase 7, after the golden set and every team box are already built, so
a competition without a pinned address loses the whole deploy to it. Pin `red01_ip` in the
Compfile for every competition on that node; the tracked definitions there already do
(.241/.242/.243, and maccdc-r-2026 at .240). Making the scan tolerate named unverifiable guests
would weaken the collision rail, so the pin stays the answer.

### The DNS transport cannot check in: gateway port 53, listener port 5353, no domain

Sliver's DNS listener comes up on 5353 while the transport map advertises gateway port 53,
and the listener starts with an empty domain set ("Starting DNS listener for []"), so a `dns://`
payload asks a resolver for `c2.<comp>.range` and gets nothing. The VyOS/pfSense port-forward is
port-for-port, so `firewall_dnat 53->…` cannot bridge the two either. The dns entries in a frozen
payload matrix are therefore decoys until the listener is created on the gateway port WITH the
competition's domain; `implant_spread draw` usually picks a working transport first, and
`implant_spread full` cannot, so a full spread dates its DNS failure against this.
