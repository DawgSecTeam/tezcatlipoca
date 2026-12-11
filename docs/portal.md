# Student portal: Quotient login → Proxmox web console

Blue teams log in with their **Quotient team credentials** and get a **browser console** (the
VM's own screen, through Proxmox) on each of their team's boxes. Opt-in per competition, deployed
on the scoring engine, non-fatal to the deploy: a portal that can't start is recorded as a
degradation and the range carries on — verify's `degradations` gate reports it as a failure.
Open deployment checks are tracked in [known-issues.md](known-issues.md).

## Turning it on

Compfile keys (`portal/portal_ops.py` owns flags, defaults and semantics): `portal 1` deploys the
portal at the end of phase 8; `portal_firewall_console 0` hides the in-path firewall's console
from teams (they own their pfSense by default); `portal_scoreboard_url <url>` overrides the
scoreboard link; `portal_hostname <host>` is printed in the competitor packet's *Web console*
section (packet text only).

Use `TEZ_PORTAL_OPEN=1` or `[portal] open = true` to start with the console gate open.
Set the packet's `portal_hostname` to the dashboard's student hostname when students should
start from the competition chooser.

## How it works

The portal (FastAPI/uvicorn, `portal/`) is published on `127.0.0.1:8443` on the engine only —
the dashboard reaches it over SSH forwarding, and operators can forward it through their own SSH session. It reads `portal-auth.conf`
(a 0600 read-only bind mount the deploy generates from the event's team + admin accounts — not the
whole `event.conf`, so a portal-app compromise cannot reach scoring/inject credentials or credlists)
and `portal.json` (boxes, nodes, console tokens), keeps gate state and the
audit trail in `state/access.json` / `state/access.log`, and relays
`WS /console/ws/<one-shot id>` to `wss://<node>:8006/…/vncwebsocket`. Deploy side:
`portal/portal_ops.py`, hooked at the end of phase 8 (`deploy_lib/phases/seed.py`); verify gate
`portal` (`verifier/portal.py`); operator CLI `portal-access.py`.

### Logins never touch Quotient

The portal reads Quotient's `[[team]]` and `[[admin]]` accounts from the generated `portal-auth.conf`,
re-reading on file modification. Students sign in with their team number and existing
Quotient team password. The team account identifies logins, console activity, and reset
requests. The private portal also accepts white-team accounts. The public proxy and the
range origin restrict public sessions to team accounts.

### VPN setup

With [remote access](remote-access.md) enabled, phase 8 includes each team's shared
enrollment command in the portal. Only that team's session can read its key.

### Competitor packet

Phase 8 embeds the run workspace's `packet.md` in the portal configuration. Signed-in teams
and white-team operators can open **Packet** from the portal before the console gate opens.
The page renders the Markdown in the browser. A run without a packet omits the navigation link.
Packet changes reach the portal the next time the portal deploy hook runs.

### Isolation

The console token can open a console on every team VM of this competition, so scoping is enforced
server-side (pinned by `tests/portal/test_portal_app.py`):

- `POST /api/console` resolves the box from the session's team; another team gets 403, same as a
  nonexistent box, so a team learns nothing about other lineups.
- Relay ids are single-use and bound to the minting session; a leaked id is burned on first use.
- The browser holds only the relay id and a VNC ticket useless without it — never the token.
- The portal listens on `127.0.0.1` only.

### The console token

`infra/console.py` mints one per-run user per node the teams live on: `tezcon-<comp>-<run_id>@pve`
(`console_user()`), role `TezConsole` = `VM.Console` only (shared across competitions, never
deleted), one ACL per team VM of this competition. The token can open no other VM, power-cycle
nothing, read no config.

- The secret lives only in the state document (`run.portal_console_tokens`); PVE reveals it at
  creation only, so a vanished token is re-created.
- Minting needs `User.Modify`, `Permissions.Modify`, `Realm.AllocateUser`, `Sys.Modify`
  (`console.REQUIRED_PRIVS`). A node whose deploy token lacks them is skipped with a recorded
  degradation (`mint_console_tokens` probes per node) and its portal runs with logins and box
  lists but no consoles.
- `destroy-competition.py` deletes exactly `tezcon-<comp>-<run_id>@pve` on every node before the
  VMs go — exact name match, never a prefix. An absent user counts as clean, so re-running
  destroy converges.

### The gate

Team consoles answer 423 until an admin opens access; logins and box lists work throughout;
admins always bypass it.

```bash
python3 portal-access.py <comp> status | open | close
```

`state/access.json` survives a re-push and is re-read per request. A re-push does restart the
portal container (`portal.json` is read once at startup), so open consoles drop and need a
reconnect.

### Public student access

In the private dashboard, open the deployed range's **Overview** and switch on
**Public student portal**. The chooser at the public hostname lists one published run per
competition. The range must have `portal 1` and be deployed with the student origin support.
Students use the chooser or the published event link. Each publication has its own path
and browser session. Switching the toggle off removes the link and closes its public
consoles. Republishing issues a new link and requires a fresh login.

Route the Cloudflare Tunnel hostname to the dashboard's separate student-only listener.
Set `TEZ_STUDENT_PORTAL_PORT` on the dashboard service. The listener accepts requests for
any hostname; `TEZ_STUDENT_PORTAL_HOST` is optional and only supplies a preferred operator link.
For a connector on another host, also set `TEZ_STUDENT_PORTAL_BIND` to an address it can reach.
The engine profile only needs
`[portal] open` when the gate should start open. Remove the former per-engine `hostname`
and `tunnel_token` profile entries before deploying this version. See the
[dashboard deployment instructions](https://github.com/DawgSecTeam/tezcatlipoca-dashboard#public-student-portal).

## Operating it

```bash
ssh -i proxmox -L 8443:127.0.0.1:8443 <vm_user>@<engine_ip>    # then http://127.0.0.1:8443
```

- `credentials.txt` gets a `Portal:` line once it's up.
- `/opt/tez-portal/state/access.log` records logins, console opens/closes, gate flips; teardown
  copies it to `competitions/<id>/portal-access.log`, and artifact collection carries it into
  `.automated-tests/<run-id>/`.

**After a box rebuild**: Proxmox's VM-destroy path removes that VM's ACL entries (the rest stay),
so re-apply:

```bash
python3 portal-access.py <comp> resync
```

`resync` reuses the recorded token (PUTs are idempotent). If it reports a token was re-created,
re-run `python3 create-competition.py --competition <comp> --from-phase 8 --yes` so the engine's
`portal.json` picks up the new secret.

**After engine recovery**: `redeploy_engine_ops` clears `portal_up`; the advertised `--from-phase
7` re-seed re-runs phase 8, which re-ships the portal with the recorded tokens.

**No console token on a node**: re-run phase 8 with a privileged token —
`TEZ_PROXMOX_API_TOKEN=<privileged token> python3 create-competition.py --competition <comp>
--from-phase 8 --yes` (phase 8's other steps are flag-guarded and skip).

## Limits

- **No clipboard.** QEMU's VGA console has no guest clipboard; the console page's *Type text…*
  button sends paced ASCII keystrokes instead.
- **RFB 3.3 cap.** PVE's `vncwebsocket` only completes an RFB 3.3 handshake and noVNC has no
  public setting for its version cap — `Console.jsx` lowers the internal `_rfbMaxVersion`;
  re-check that field on a noVNC upgrade.
- **The engine healthcheck does not watch the portal** — `range-healthcheck.sh` is baked into the
  engine template, and changing it would rebuild every competition's engine template for an
  opt-in feature. The container has its own Docker healthcheck and `restart: unless-stopped`.

## Frontend

`portal/frontend/src/ui-kit/` is a read-only vendored mirror of `tezcatlipoca-dashboard/web/src/ui-kit/`
(the image builds on `portal/` alone, so no cross-tree imports). Never edit files under
`portal/frontend/src/ui-kit/` directly — edit the canonical copy in `tezcatlipoca-dashboard` and run
`python3 scripts/sync-ui-kit.py`. `tests/portal/test_ui_kit_sync.py` enforces both the SHA-256
manifest (`ui-kit.manifest.json`) and byte-for-byte parity when the sibling dashboard checkout is
present. noVNC is pinned to its GitHub release tarball with an integrity hash in
`portal/frontend/package-lock.json`. The release source provides ES modules that Vite can build. The
image builds the UI itself (`npm ci` + `vite build`, Dockerfile stage 1), so a deploy host needs no
Node. Local dev: `cd portal/frontend && npm install && npm run dev` (Vite proxies `/api`, `/healthz`
and the console websocket to `127.0.0.1:8443` — a local uvicorn portal, or a real engine's portal over
`ssh -L`).

## Verification

`verify-competition.py` runs the `portal` gate when the Compfile enables it, probing the engine's
`127.0.0.1` listener for health, a team login sees exactly its own
boxes, the gate (423 while closed), cross-team console refused (403), an admin login, one console
relayed per node in `portal.json` far enough to read the `RFB 003.` greeting (a node with no box
sample is a named FAIL), and a relay id refused on reuse. Check the Cloudflare route separately
with a published staging range. The engine probe is `portal_ops.check_portal`. `--portal-concurrency N` opens N relays at once across team boxes so
`pveproxy` is exercised at event size instead of one at a time (`verifier/cli.py`). Offline
coverage: `tests/portal/` (`test_portal_*.py`, `test_pve_console_ops.py`).
