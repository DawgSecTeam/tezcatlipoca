# tlaloc

The red-team component of the tezcatlipoca scoring range: an **assume-breach** CCDC red teamer that holds
pre-planted access, pressures scored services, and adapts to blue. The code in `tlaloc/` is the authority — this
file is the map; invariants: [AGENTS.md](AGENTS.md). It lives INSIDE the range engine ([tezcatlipoca](../README.md))
— staged in phase 7, armed at event start (phase 8); no engine selector, no fallback. Ownership + deploy:
[docs/deploy.md](docs/deploy.md).

## What it does

Scored services going down is the whole score. Already inside at T0, each cycle it reads the scoreboard
mirror + blue's restores, checks artifact health (dead artifacts = the re-plant trigger), builds the
**bounded candidate list** from world state + ROE (`policy.py`), asks **clef** to choose (`decide.py`),
executes the pick **through the one gate** (`effects/`), and logs the chain. No model is required: clef
down → deterministic #1; LLM down → all but command authoring; both down → the deterministic ladder.

## Quickstart

```bash
cd tlaloc                                   # from the tezcatlipoca checkout root
python3 -m pytest tests -q                  # the ONLY test runner (docs/testing.md)
python3 -m tlaloc --comp /path/to/competition status      # beliefs
python3 -m tlaloc --comp /path/to/competition candidates  # the bounded option list
python3 -m tlaloc --comp /path/to/competition decide      # one decision, no action
python3 -m tlaloc --comp /path/to/competition decide --execute
# the event loop (on red01; refuses to run anywhere else unless --dry-run)
python3 -m tlaloc --config /etc/tlaloc/config.yaml --comp /path/to/competition run
```

On red01 the loop runs from `tlaloc.service` (`systemd/`). Subcommands: `run`, `seed`,
`status`, `candidates`, `decide`, `report`, `restore-table`, `verify-config`, `c2-prep`.

## Layout

Module map and ownership: [docs/architecture.md](docs/architecture.md) · config reference:
`config.example.yaml` · loop unit: `systemd/tlaloc.service` · tests: `tests/` (pytest only).
Open defects backlog: [TLALOC_ISSUES.md](../TLALOC_ISSUES.md) (repo root).

## Status

Deterministic by default, model-assisted by exception; everything logged with its reason.
Invariants: [AGENTS.md](AGENTS.md). Tested offline — coverage: [docs/testing.md](docs/testing.md);
the live half is a scrim, wired in `red/tlaloc_ops.py` + `red/tlaloc_plant.py` (phases 7–8),
no live C2 offline.
