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

The queue's competitions checkout carries 41 uncommitted changes (2026-10-27) that drop the
`-fix` suffix from every box `template` (`base-ubuntu24.04-fix` -> `base-ubuntu24.04`, same for
`base-debian13-lite`). On hdd-150 the `-fix` templates do not exist, and run-c5c6b144 seeded
the un-suffixed names successfully; the field node (zfs-193, currently unreachable) is
documented as shipping `-fix`. Reverting the checkout breaks the live node; committing it
breaks the field node. Fix at the root: resolve each box's template per node (the way `red01`
resolves `proxmox.template_vm_id` by vmid), or give both nodes the same template names. Do
not blanket-revert or blanket-commit the drift.

### gcp provider: what remains open

The gcp backend runs the full eight-phase deploy for a mixed Linux + Windows range (engine
template, six golden images, team boxes, AD promotion and plants, Sliver C2, the day-0 seed,
prepared machine-image points, injects) and the teardown verifies its own estate clean.

Refused at preflight by NAME, never a silent half-deploy:

- **In-path firewalls** — pfSense cannot run on GCP at all; VyOS needs an imported appliance
  image tier, not the PVE clone path. Refusal names the box.
- **unmanaged appliance boxes** — same tier, no gcp path.

Still open on gcp:

- **portal consoles** — there is no VNC on GCP, so the portal's vncproxy tier has no gcp path.
  A browser-SSH console gateway is the pending design; `portal 1` ranges deploy on proxmox only.
- **prepared-range fingerprint** — `prepared/fingerprint.py` probes PVE channels (VM configs,
  snapshot lists, guest-agent exec), so `record`/`check` are a note on gcp: a prepared reset
  there restores the machine images but has no behavioural reading to compare against.

Reset parity: every reset-shaped redeploy mode routes through the provider. PVE moves a disk
back in place; a gcp machine image restores by RECREATING the instance, and the provider
re-records the engine's and red01's re-assigned public addresses (only the engine's recreate
may write the engine field — red01 also carries a public address). The mode refreshes the
state document after the rollbacks, so the waits, the held red01 and the write-back all use
the new addresses. `--mode reset`'s ladder is platform-complete: `tz-ready`/`tz-base` recreate
through the provider and the third rung recreates the box from its GOLDEN IMAGE with the
deploy's own creator, then runs the same post-`tz-base` convergence and re-takes the points.
The health probe uses the platform's channel (gcp Windows: the sshd its startup script
installs; PVE: the guest agent). `--mode prepared` resets the whole range — boxes, red01 and
the engine — and holds red afterwards; `--mode resync` re-sets passwords over ssh on gcp.
Taking a point stops the machine for the image and starts it again, so every point is a
reboot: a multi-NIC guest whose deploy-written netplan did not mark the extra interfaces
`optional: true` never finishes `systemd-networkd-wait-online` (no timeout, so the boot
hangs) — the deploy writes them optional on gcp.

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

