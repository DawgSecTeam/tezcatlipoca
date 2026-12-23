# Tezcatlipoca — Authoritative Architecture & System Contract

`tezcatlipoca` is a deterministic, zero-intervention cyber-defense competition range engine. Given a competition bundle (`Compfile` + JSON rosters, or a compiled `packet.yaml`) and a target provider profile (`tezcatlipoca.toml`), it synthesizes templates, provisions isolated multi-team networks and VMs, configures Active Directory and vulnerable services, pre-seeds red-team access, verifies every range invariant, supports fast mid-event resets, archives run evidence, and tears down to a verified-clean estate.

This document is the **normative contract** future runs, features, and audits check against. Descriptive module maps and phase internals live in `docs/architecture.md` and `docs/internals.md`; whenever code or descriptive docs diverge from an invariant here, that divergence is a defect.

---

## 1. System Boundaries & Single-Authority Rules

1. **Provider Boundary (`providers/{proxmox,gcp}`)**: All hypervisor and cloud mutations route through the active platform provider. Higher layers (`deploy_lib`, `quotient`, `guests`, `verifier`, `redeploy`, `teardown`, `red`, `portal`) never hardcode platform-specific topology assumptions. Capabilities unsupported by a provider fail closed during preflight.
2. **State Authority (`estate-state.json`, schema v2)**: Single per-run state document in `competitions/<id>/` owning run identity (`run_id`, `platform`), component statuses, template hashes, freeze locks, and prepared-snapshot metadata. Writes are atomic and lock-serialized.
3. **Configuration Authority (`tezcatlipoca.toml` / `estate/config.py`)**: Typed, immutable `Config` resolved once (`CLI > TEZ_* env > TOML > _SPEC default`) before execution. Unknown keys or invalid types fail closed at load.
4. **Vulnerability & Service Catalog (`nakon`)**: Invoked strictly via CLI (`randomize`, `catalog`, `deploy`). Range VMs and the scoring engine never receive `vulndb` credentials; remote execution ships a self-contained bundle holding only the competition's resolved configurations.
5. **Estate Ground Truth (`infrastructure-status.md`)**: Live hostnames, node names, datastores, token names, base template IDs, shared-service IPs, and cloud project IDs exist **only** in gitignored local `infrastructure-status.md` and local config/env files—never in tracked code, docs, prompts, commit messages, or test fixtures.
6. **Secret Hygiene**: Per-competition secrets (`passwords.json`, `teams.json`, `credentials.txt`, SSH keys) are minted with mode `0600`, preserved idempotently across resumes and redeploys unless rotation is requested, and passed to guests or the engine only over stdin, a 0600 file, or a context-quoted literal (`shlex.quote`/`ps_quote`) — never unescaped shell, SQL, or PowerShell interpolation, and never in a process argv that a same-uid peer can read.

---

## 2. Non-Negotiable Safety & Isolation Invariants

1. **Run-Scoped Ownership & Blast Radius**: Every created resource (VM, template, disk, snapshot, bridge, VPC/subnet/router/NAT/route/firewall, console principal, external VPN route) carries `{tezcatlipoca, comp-<slug>, run-<hex>}` (or the platform's equivalent label/comment encoding).
   - No deploy, GC, orphan-reclaim, or teardown path ever modifies or deletes a resource lacking full ownership proof or belonging to another `run-<hex>`, nor sweeps cluster/zone namespaces without verifying cluster-wide non-existence and ownership.
   - Concurrent runs—even of the same competition ID—coexist safely from separate worktrees when assigned disjoint placement slots.
2. **Side-Effect-Free Preflight & Plan**: `--plan-only` and preflight checks execute **before** minting secrets, clearing teardown journals, mutating local competition files, or mutating provider state. Declining an interactive confirmation prompt releases the locks and slot reservations the attempt claimed, leaving the workspace and placement unchanged. `--plan-only` validates the competition's inputs with the same boundary validator the deploy uses.
3. **Tenant & Network Isolation**:
   - Each team occupies an isolated `192.168.<id>.0/24` segment. Inter-team forwarding (both IPv4 and IPv6) and team-to-management-LAN forwarding are dropped by default and continuously re-asserted across container restarts and VM reboots.
   - Engine-hosted helper services (such as package caches or relays) bind only to intended interfaces and forbid HTTP `CONNECT` or arbitrary proxying to loopback, management subnets, or other teams.
   - Out-of-band participant access (student portal noVNC and Headscale subnet routing) scopes every credential strictly to its own team's VMs/subnet and terminates active sessions immediately when access is closed.
4. **Red-Segment Asymmetric Routing**: `red01` resides on an isolated per-run red segment (`10.200.0.0/24` on the private bridge `vmbrR<run hex>`; red01 holds `10.200.0.10`, the engine `10.200.0.1`). Red-to-blue traffic routes via the engine **without** SNAT so defenders see `red01`'s true source IP and can block it; blue-to-red traffic is dropped except on engine-DNAT'd C2 callback ports (and satellite jump relays on multi-node deployments).

---

## 3. Canonical Lifecycle & Phase Invariants

1. **Packet Compilation (`generate-packet.py` / `compile-packet.py`)**: Validates box/service schemas, credential rules, platform IP bounds, catalog existence, broken-pin denylists, and Quotient check mappings at compile time, emitting an explicit `packet-fidelity.md` accounting (`exact`, `substituted`, `unsupported`).
2. **Content-Addressed Templates (Phases 1–4)**:
   - Engine and golden templates stamp `tezcatlipoca-m4 hash=<sha256>` over **all** material build inputs (platform, base image identity, bootstrap scripts/firewall units, pre-clone stage configs, and deploy code paths).
   - Across worktrees on every supported platform, matching hashes reuse kept templates; drifted hashes rebuild unless frozen.
   - Windows templates participating in Active Directory as a **dc** remain unbooted/sysprepped at the golden tier so every cloned team forest generates a distinct `DomainSID`.
3. **Clone, Domain, Late Plant & Trail Wipe (Phases 5–7)**:
   - Team boxes materialize from goldens with requested CPU, memory, and non-shrinking disk sizes, and converge on platform-adjusted target IPs (`last_octet` on Proxmox; `last_octet + 1` on GCP where `.1` is fabric-reserved and `.2` is the engine).
   - Per-team AD forests promote and join members with verified bidirectional DC machine-account trust.
   - Configuration stages execute in strict dependency order (`predomain` -> `domain` -> `final` -> service fixups -> `late` account-mode misconfigs), followed by assume-breach red seeding (`red/manifest.json`) and operator log/history wiping so late file-permission vulnerabilities and clean forensic baselines survive into the prepared snapshot.
4. **Prepared Restore Point & Symmetric Activation (Phase 8)**:
   - Quotient's `event.conf` targets each box's exact platform-resolved IP, seeds the database with the **competition clock stopped**, and deploys the student portal (if enabled).
   - `tz-ready` (guest + engine snapshots/machine-images) and `prepared-fingerprint.json` are captured **while the clock is stopped and live red loops are disarmed**, guaranteeing a clean, unelapsed restore point regardless of `--hold-start`.
   - After `tz-ready` completes and engine HTTP health is re-verified: `--hold-start` exits paused and disarmed; otherwise (or on `competition-ops.py start`), C2 implants/listeners arm and Quotient + all enabled red engines (`tlaloc`, `c3rberus`) start together.
5. **Mid-Event Lifecycle & Redeploy Ladder**:
   - `competition-ops.py` (`start`, `freeze`, `resume`, `end`, `status`) transitions Quotient scoring and all active red services (`tlaloc`, `c3rberus`) in lockstep, persisting state transitions atomically at each step. `end` then suspends every team box carrying the run's full ownership set (the engine, red01 and goldens stay up); a paused VM is left untouched on re-run, and `ended` is recorded only after every team box is paused.
   - Redeploy modes (`rollback-ready`, `rollback-base`, `reconfigure`, `resync`, `reset`, `prepared`, `rebuild`, `engine-recovery`) preserve competition credentials (in canonical `credentials.txt` schema) and network enrollments. `redeploy --mode prepared` restores `tz-ready` to a state behaviorally indistinguishable from a fresh held Phase 8 deploy.

---

## 4. Adversary (`tlaloc` / `c3rberus`) & Scrim Contract

1. **Deterministic Execution Gate**: Every red effect passes through a deterministic, non-LLM gate enforcing kill-switch absence, strict team-box IP targeting (excluding engine gateway, network, and broadcast addresses), OS-specific destructive-command linting, and retry ceilings.
2. **ROE & Availability Floors**: Escalation ladders honor both percentage (`at_pct`) and elapsed-minute (`at_min`) thresholds in monotonic order. Availability is gated per target service — the scoreboard must show it UP for at least 3 consecutive rounds (`MIN_UP_ROUNDS`) and red must not have taken it down inside its last 3 rounds — with `caps.grace_min` as the opening discovery window when the ladder is off; the legacy team-level caps (`min_standing`, `max_down`, `impact_cap_per_team`) were removed (unenforced since `ec3f639`) and are now refused at deploy time.
3. **Scrim Validity (`run-agent-scrim.py`)**: Preflight validates every distinct `(endpoint, model)` pair for red and blue agents. Scrim reports lead with blue presence and red-blue interaction counts; a run without live blue agent activity is graded as a failed scrim regardless of red execution metrics.

---

## 5. Verification, Freeze & Teardown Guarantees

1. **Fail-Closed Tri-State Verifier (`verify-competition.py`)**: Gates (`logins`, `services`/`pins_registered`, `isolation`, `firewall_in_path`, `portal`, `remote_access`, `misconfig`, `injects`, `round_loop`, `telemetry`, `plant_coverage`, `degradations`, `domains`, plus opt-in `red_identity`/`red_teams` and the packet gates) return `PASS`, `FAIL`, or `SKIP`. Unprovable probes never report `PASS`; a gating `SKIP` fails the run unless waived with `--allow-unverified`, and blocks `--freeze`.
2. **Immutable Event Freeze (`--freeze`)**: Requires 100% passing gates, passing plant coverage, the complete freeze gate set (strict services, red identity, per-team red reachability, and the packet gates for a packet comp), and zero uncommitted deploy-code changes. Once frozen, template rebuilds on drift and full teardowns without `--end-of-competition` are refused.
3. **Evidence-First, Verified-Clean Teardown (`destroy-competition.py`)**:
   - Destructive paths (including `--team`) require interactive confirmation or `--yes` and respect `frozen` locks.
   - Before destroying compute, teardown collects red reports, blue box logs, and Quotient state into archival storage (`~/.tezcatlipoca/automated-tests/`), recording any unreachable sources in `collection.json`.
   - `--teams-only` destroys all team VMs, `red01`, the live engine, and ephemeral network/NAT/bridge fabric while retaining only hash-stamped templates for reuse.
   - Teardown exits `0` **only** when a post-destroy provider query confirms zero owned resources remain in the target scope on the range's active platform.

---

## 6. Repository & Test Hygiene Contract

1. **Hermetic Offline Test Suites**: `pytest tests/` and `pytest tlaloc/tests/` run offline with zero live estate dependencies.
2. **Clean Tracked Tree**: `.gitignore`, `.gitmodules`, and tracked files stay mutually consistent; scratch notes, private keys, runtime state, and live estate identifiers never land on `main`.