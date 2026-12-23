# Known issues — open only

Fixed issues are deleted, not archived — git history is the record. Each entry states what is broken, what the code does today, and what would close
it.

### A PVE `/qemu` listing 500s when a VM's config vanishes mid-list

PVE reads each VM's config while building the list, so a conf removed between two entries breaks the response (`500 Configuration file
'nodes/proxmox/qemu-server/<vmid>.conf' does not exist`) and aborts a teardown estate step mid-sweep. The destroy path treats a config read on a
vanished VM as "already gone" (`infra/ownership.py::_vm_config_or_none`); the list call itself has no such retry — `providers/proxmox/pipeline.py`
issues the raw `GET /nodes/{node}/qemu`, and neither `teardown/machinery.py` nor `teardown/team_ops.py` wraps it. A single retry on that 500 would
close it; re-running the destroy works because the conf is gone by then.

### The harness can lose the engine API mid-event and capture an empty scoreboard

Scoreboard snapshots can stop mid-run (`/api/teams` answers an empty body — `ValueError: /api/teams is not JSON: ''`, `scrim/quotient_api.py`) while
the engine itself stays healthy and keeps scoring; the final capture is then empty (`final-scoreboard.json` with `capture_incomplete`,
`scrim/evidence.py`), so that half of the event has no scoreboard evidence. The cause of the empty response is unexplained and still open.

### Red's evidence tar cannot finish inside its 300 s cap

Teardown's verdict capture tars `/var/lib/tlaloc` off red01 with a 300 s cap (`red/tlaloc_evidence.py::pull_evidence`, `timeout=300`). After a c2-prep
the directory can hold gigabytes of implants, so the capture times out and the verdict archive is lost for exactly the runs worth reading. Either the
cap or the archive's contents has to change — the manifest and verdict files are what the report needs, not the binaries.

### Teardown debris the run queue cannot reach

Ranges outlive the runs that built them when no live queue record resolves to them (a manual run, an archived workspace). No destroy walks them, and
their bridges refuse the next deploy of the same competition. They are identifiable — the bridge comment and the VMs' tags name the comp and run — and
reclaimable with `destroy-competition.py --orphan-comp <comp> --orphan-run <run-tag>`, which takes only that run's VMs and only the bridges whose
comment names it. Open operator decisions: the `comp-scrim-one-light` `run-166a1729` set (forgotten weight or someone's range?), the stopped-template
sets (kept-by-design caches, reclaimed by a full teardown of that competition) — and `comp-sliver-practice-4box` `run-0f6aa2d3` must NOT be reclaimed:
its engine backs a range the live queue still reads as live.

### A live range's recorded per-box tags can disagree with the node

A workspace recorded one run id for its team boxes while the VMs themselves carry another (an adoption/re-stamp between attempts). The workspace's own
ownership run id is what a destroy matches, so this may be a stale record rather than a mismatch — but it is unproven either way, and the difference
is "tears the range down" versus "reports clean while the VMs keep running". Read the workspace's `estate-state.json` before assuming a destroy covers
it.

### Packet nested-key typos are still accepted

The packet compiler rejects unknown keys at the profile, `event`, `domain`, `credentials` and `boxes` levels
(`config/packet_ops.py::_check_unknown_keys`), but the nested `services[]`, `injects[]`, `schedule[]`, `scoring.weights` and `packet.source/omissions`
maps keep their open schemas (catalog-defined var names and username keys are genuinely open). A typo such as `services[].dispay` is therefore still
silently ignored. Raise those schemas deliberately when the catalog var surface is known.

### Student portal staging

The named Cloudflare hostname and a two-node Proxmox range still need a staging acceptance run. See [public student
access](portal.md#public-student-access).

### Proxmox template names need live acceptance

Alternate `-fix` name resolution (`golden/golden_target_ops.py::resolve_template_name`) is described in [Template
copies](multi-node.md#template-copies). A two-node deployment still needs to confirm each node builds from its own base template and that the
dashboard can seed from the tracked competition definitions without local edits.

### gcp provider: what remains open

Refused at preflight by name, never a silent half-deploy (`providers/gcp/preflight.py`): **in-path firewalls** (no appliance image tier on gcp;
pfSense cannot run there at all), **unmanaged appliance boxes**, and **`--mode engine-recovery`** (Proxmox-only, `redeploy/redeploy_engine_ops.py`; on
gcp use `--mode prepared` or redeploy from a fresh worktree). Still open:

- **Portal consoles** — there is no VNC on GCP, so the portal's vncproxy tier has no gcp path; a browser-SSH console gateway is the pending design. `portal 1` ranges deploy on proxmox only.
- **Static external IPs** — `instances.insert` refuses every reference shape of a reserved static regional address on this project, so the deploy attaches the engine's mgmt address as EPHEMERAL and records the realized IP in the state document (`providers/gcp/instance_ops.py`); a resume reuses the same engine. Stop/start also re-assigns ephemeral addresses, which the provider re-reads after each snapshot. Revisit a static pin only if the API starts accepting its own reservations.
- **Live acceptance** — the engine's cloud-init/package checks over direct SSH and every `tz-base` image's post-restart probe still need a confirming run without false post-snapshot SSH failures.

### red01's in-band address selection cannot succeed on the shared realm node

`select_red_ip` (`red/red01_ops.py`) selects nothing unless every running guest's management address is verifiable, and the realm node runs co-tenant
appliances that expose none. The refusal is correct — a guessed address could land on another tenant — but it arrives in phase 7, after the golden set
and every team box are already built. Pin `red01_ip` in the Compfile for every competition on that node; making the scan tolerate named unverifiable
guests would weaken the collision rail, so the pin stays the answer.

### The DNS transport cannot check in: gateway port 53, listener port 5353, no domain

Sliver's DNS listener comes up on 5353 while the transport map advertises gateway port 53 (`red/sliver_ops.py` `PORTS`), and the listener starts with
an empty domain set, so a `dns://` payload asks a resolver for `c2.<comp>.range` and gets nothing. The VyOS/pfSense port-forward is port-for-port, so
`firewall_dnat 53->…` cannot bridge the two either. The dns entries in a frozen payload matrix are therefore decoys until the listener is created on
the gateway port WITH the competition's domain; `implant_spread draw` usually picks a working transport first, and `implant_spread full` cannot, so a
full spread dates its DNS failure against this.
