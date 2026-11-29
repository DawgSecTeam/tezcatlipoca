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
- **redeploy's reset modes** — every reset-shaped mode now routes through the provider
  (`redeploy_reset_ops._points`/`_rollback`): PVE moves a disk back in place, a gcp machine
  image restores by RECREATING the instance (`providers/gcp/pipeline.restore_point_rollback`,
  which re-reads the spec off the live machine and re-records the engine's re-assigned
  address). `--mode prepared`, `--mode reset` and the `rollback-ready`/`rollback-base` ladder
  are wired for both platforms and unit-covered; the first LIVE reset on gcp exercises the
  recreate. `--mode reconfigure` never resets disks and is unchanged.
- **restore points reboot** — a machine image requires a stopped instance, so taking `tz-base`/
  `tz-ready` reboots the machine. A multi-NIC guest died there until its deploy-written netplan
  marked those interfaces `optional: true` (2026-11-29): `systemd-networkd-wait-online` has no
  timeout and gated the whole boot on NICs the guest does not own.
- **prepared-range fingerprint** — `prepared/fingerprint.py` probes PVE channels (VM configs,
  snapshot lists, guest-agent exec), so `record_fingerprint` is skipped on gcp; a prepared reset
  there restores the disk images but has no behavioural reading to compare against.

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

