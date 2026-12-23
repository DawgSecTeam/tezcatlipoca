# Quotient + nakon range automation

Scoring-range driver for Proxmox VE and Google Compute Engine. `create-competition.py` generates
Quotient's scoring config and nakon's machine list, then runs the eight-phase deploy. Companion
scripts: `verify-competition.py`, `redeploy-competition.py`, `destroy-competition.py`,
`competition-ops.py`. Normative specification: [architecture.md](architecture.md); phases and
components: [docs/architecture.md](docs/architecture.md).

**A deploy mutates real estate infrastructure.** Teardown goes only through
`destroy-competition.py`, which destroys only what the deploy's own ownership tags/labels prove it
created.

## Quickstart

Prerequisites — API token or GCP credentials, templates/image map, SSH keypair, `vendor/nakon`
install, vulndb reachability — are in [docs/usage-people.md](docs/usage-people.md). Estate ground
truth (hosts, tokens, template vmids, live ownership) is in the gitignored
`infrastructure-status.md`: read it before any deploy.

```bash
git clone <url>
git clone <nakon-url> vendor/nakon        # local nakon install (+ vendor/nakon/.env)
git clone ../tezcatlipoca-competitions    # competition definitions; sibling checkout
cp tezcatlipoca.example.toml tezcatlipoca.toml   # real values; stays out of git
python3 create-competition.py             # interactive
python3 create-competition.py --help      # flags: docs/usage-agents.md
```

Scripted and agent-driven use: [docs/usage-agents.md](docs/usage-agents.md). Practice runs must
run from a fresh worktree off `main` — see [AGENTS.md](AGENTS.md).

## Dashboard

Range runs go to [DawgSecTeam/tezcatlipoca-dashboard](https://github.com/DawgSecTeam/tezcatlipoca-dashboard)
(address/token: `infrastructure-status.md`); competition definitions live in
[DawgSecTeam/tezcatlipoca-competitions](https://github.com/DawgSecTeam/tezcatlipoca-competitions).
The dashboard runs each job in a per-run engine worktree at a pinned ref; direct driver runs are
the recovery path. Details: [docs/usage-agents.md § central runs](docs/usage-agents.md#central-runs-the-dashboard).

## Documentation

**[docs/README.md](docs/README.md) is the full index** — every doc, grouped by what it is for.