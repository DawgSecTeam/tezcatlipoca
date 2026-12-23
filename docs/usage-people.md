# Usage — people

Interactive operation: one-time setup, templates, env vars, running a deploy. Scripted use: [usage-agents.md](usage-agents.md). Browser front end + run queue: [tezcatlipoca-dashboard](https://github.com/DawgSecTeam/tezcatlipoca-dashboard) (address and credentials: `infrastructure-status.md`, gitignored).

## Prerequisites (per Proxmox host)

- **API token**: user + token with `PVEAdmin` at `/`, or at minimum `VM.Allocate`, `VM.Clone`, `VM.Config.All`, `VM.PowerMgmt`, `Datastore.AllocateSpace`, `Datastore.Audit`, `Sys.Modify`, `SDN.Use`.
- **Templates**: see below. An in-path firewall lineup (`in_path: true`) also needs a `pfsense`/`vyos` provision template per node ([environment-facts.md](environment-facts.md#templates)) and the seed `competitions/<id>/pfsense/pfsense-config-orig.xml`.
- **SSH keypair**: `ssh-keygen -t ed25519 -f ~/.ssh/range_key -C range-automation -N ""`
- **Tooling**: `pip install toml requests python-dotenv pyyaml urllib3`
- **Config**: `cp tezcatlipoca.example.toml tezcatlipoca.toml`; gitignored — see [Configure the event](#configure-the-event).
- **vulndb**: nakon's build/randomize run on your workstation, so vulndb must be reachable from it; the engine needs none. Connection details go in `vendor/nakon/.env`.

## Templates

Every VM is a clone of a hand-built Proxmox template, and the two roles differ:

- **Engine template** (`proxmox.template_vm_id`; the base the per-competition engine template is built from): its cloud-init is never rewritten, so whatever account/key/sudo is baked in is what every clone gets. The engine clone's cores/memory/disk are forced from `ENGINE_*` in `estate/apply.py`, so the template's disk must be at least that big (Proxmox can't shrink).
- **Box templates** (`boxes.json` `template`): the clone sets `ciuser`/`cipassword`/`sshkeys` from the competition's box login. The template only needs working cloud-init and at least the cpu/memory/disk its `boxes.json` entries request.

Build procedure per template: base VM from a cloud-init image with `qemu-guest-agent` → seed the
engine account (`engine.username`, `ssh.public_key`, passwordless sudo) on the engine template
only → `cloud-init clean --logs --seed` immediately before shutdown (skipping it is silent) →
`qm template <vmid>; qm set <vmid> --tags template` (the deploy finds box templates by exact name
among tagged VMs) → verify with a scratch full clone → wire the engine template in as
`template_vm_id` under `[proxmox]`.

**Pin the API TLS**: `[proxmox]` must set `tls_fingerprint` (the pveproxy certificate sha256) or
`ca_bundle` — the estate API refuses an unpinned `https://` connection because the API token is
near-root and every box password crosses that channel. Read it with
`openssl s_client -connect HOST:8006 </dev/null 2>/dev/null | openssl x509 -fingerprint -sha256 -noout`.
Remote access additionally requires `[headscale] ssh_host_key`.

Platform-specific template gotchas (Alpine, Fedora, Windows, firewall provision templates):
[environment-facts.md § templates](environment-facts.md#templates) — the canonical list. Host-specific
names/vmids: `infrastructure-status.md`.

## Configure the event

The deployment surface is **`tezcatlipoca.toml`** at the repo root, copied from
`tezcatlipoca.example.toml` and gitignored; the full key set and every default are `_SPEC` in
`estate/config.py`. The profile holds no secrets: a token is **named, not stored** —
`proxmox.api_token` is set in the environment only (`TEZ_PROXMOX_API_TOKEN`).
`proxmox.datastore` must support snapshots (ZFS, LVM-thin, Ceph, qcow2) — the rollback modes need
them. `proxmox.node` defaults to a placeholder; set it per host.

Every key accepts an env override and the env wins (the dashboard injects per-run values): naming
and precedence are canonical in [architecture.md § secrets and state](architecture.md#secrets-and-state).
`TEZ_CONFIG` points the whole read at another file; `.env` is loaded by the entrypoints as one more
env layer. Per-run identity: `knobs.scoring_vmid` and `knobs.team_identifiers` (set them explicitly
on any shared host; see [environment-facts.md § vmid occupancy](environment-facts.md#vmid-occupancy)).
The `--scoring-vmid` / `--team-identifiers` flags win over both.

The Google Cloud platform adds a `[gcp]` section: `zone`, `credentials_path`, `ingress_sources`
(operator egress CIDRs allowed onto the engine's SSH + scoreboard — preflight refuses without it,
and `0.0.0.0/0` is refused), `max_engine_nics`, `windows_service_account` /
`windows_service_account_scopes`, and `[gcp.image_map]` (template name → `{project, image}`).
Env names follow the same derivation rule (`gcp.zone` → `TEZ_GCP_ZONE`,
`gcp.windows_service_account_scopes` → `TEZ_GCP_WINDOWS_SERVICE_ACCOUNT_SCOPES`). Deploy with
`--platform gcp`; concept map: [architecture.md § platform providers](architecture.md#platform-providers).

Generated per competition, not config: the team roster with passwords, the box list, the box login
and the event name are minted from the competition dir into the state document, `teams.json` and
`credentials.txt`. Teams are named `team1…`, identifiers 101+ (`collect_teams()`), fresh passwords
every run. Box `name` doesn't decide scoring; the services picked do, mapped through
`_SERVICE_TO_CHECK` in `quotient/setup.py` — an unmapped service gets no check and a warning.
To pin services/misconfigs: [usage-agents.md](usage-agents.md#pinning).

### Domain-join boxes and usernames

`domain_roles.json` (`{"dc01": "dc", "member01": "member"}`) drives the per-team AD forests —
mechanics: [architecture.md § windows and domains](architecture.md#windows-and-domains). `users.json`
holds the **box login** and the **credlist accounts** (exactly 3, the accounts Quotient's
Ssh/Smtp/Imap/Sql/Ftp checks use — written to each Linux box's `<box>.credlist` on the engine);
absent = the `*_DEFAULT` values in `common/utils.py`. Format:
[usage-agents.md § pre-authoring](usage-agents.md#pre-authoring).

## Run it

`python3 create-competition.py` asks reuse-or-new, team count, generates the nakon list
(`nakon randomize`), then runs the phases ([architecture.md](architecture.md#phases)). Credentials
land in `competitions/<id>/credentials.txt` (0600) — the only place passwords are shown.
**Teardown**: `python3 destroy-competition.py --competition <id>`
([usage-agents.md](usage-agents.md#destroy-competitionpy)). **Add a box type**: build and tag the
template; it appears in the picker. **Add a team mid-event**: not a supported flow — don't rerun
`create-competition.py` (it regenerates every password).

## Recovering boxes mid-event

Every box carries two disk-only snapshots — `tz-base` (after boot/DNS/login, before post-clone
planting) and `tz-ready` (phase 8, a built but **uncompromised** range); red01 and the engine carry
`tz-ready` too. Modes, selection flags and examples: canonical in
[usage-agents.md § redeploy-competition.py](usage-agents.md#redeploy-competitionpy). Always
`--dry-run` first; rollbacks discard the team's changes, `reconfigure` doesn't; run
`verify-competition.py` afterward.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Phase 7 errors `team_beacons is not supported` | The Compfile sets the unsupported `team_beacons` flag; remove the line |
| `apt-get` fails on a fresh clone | Racing `unattended-upgrades` for the dpkg lock; the deploy retries (`guests/box_settle_ops.py`) — rerun the phase if it loses |
| Everything down after an engine reboot | Docker rebuilt `FORWARD`; `sudo systemctl restart range-firewall.service` (normally automatic) |
| Quotient panics on credlist | A check references a credlist that wasn't staged; the per-box `<box>.credlist` files are pushed with `event.conf` — check `config/credlists/` on the engine |
| Services all down | If `ss -ltnp` shows the service listening, compare `/opt/quotient/config/credlists/<box>.credlist` with the box's accounts (`Sql` needs a matching database user) |
| Teams reach each other | `range-firewall.sh` not applied; run `sudo /usr/local/sbin/range-firewall.sh`, check `iptables -L FORWARD -n` for the inter-team `192.168.0.0/16 DROP` |
| No `tz-ready` snapshot | Thick LVM; use `reconfigure` or `rebuild` |