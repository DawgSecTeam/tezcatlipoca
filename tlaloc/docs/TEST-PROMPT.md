# tlaloc — independent test prompt

Paste the block below into an agent session with shell access on the ops host
(hosts/endpoints: `infrastructure-status.md`). Offline half ~15 min; the live half
needs red01, clef and a scrim window. Trust nothing in this repo's docs.

---

You are the independent tester for **tlaloc**, the rebuilt CCDC red-team agent. Verify rather than
assume: tlaloc lives IN the range engine (the `tlaloc/` folder of the tezcatlipoca checkout) and is the
only red engine — staged in phase 7, armed at event start (phase 8); no engine selector, no fallback.
Design: this folder's `docs/`; invariants: `AGENTS.md`. Engine integration: `red/tlaloc_ops.py` +
`red/tlaloc_plant.py`; the Compfile's `red.*` block is the ROE, not an engine selector.

## Rules of the test

1. **Report actual output** — never claim a pass without the command and its real
   result. 2. **The code wins** over any doc; a disagreement is a finding.
3. **Do not touch the range** — no team-box SSH, red01, deploy or scrim; only the
   clef probe and dry-run smoke (step 4) may touch the network. Fixes keep the suite
   green (before/after evidence); no commits. Timestamps in EST/EDT.

## Step 1 — orient (5 min)

Read `README.md`, `AGENTS.md`, the `docs/` above, then `tlaloc/run.py`, `tlaloc/effects/base.py`,
`tlaloc/effects/__init__.py`, `tlaloc/decide.py`, `tlaloc/policy.py`. Answer in your own words: the cycle, the
single action path, what decides "can I do this?", each model-down case. Anything not answerable from the code
is finding #1.

## Step 2 — the suite, and from a clean clone (5 min)

```bash
cd tlaloc                                     # from the tezcatlipoca checkout root
python3 -m pytest tests -q                   # expect: green (count drifts)
C=$(mktemp -d) && git clone "$(git rev-parse --show-toplevel)" "$C/t" \
  && cd "$C/t" && python3 -m pytest tlaloc/tests -q   # clean clone, same count
```

Both must be green with the same test count — a repo that only works in its working copy is a failed repo.

## Step 3 — the invariant audit (10 min)

Audit every `AGENTS.md` § Non-negotiable invariant against the code, plus:

1. **The gate is per command** — kill switch per command, `ensure_target` first,
   POSIX **and** Windows lint on free-form text. **Nothing is deleted** — every
   `rm`/`Remove-Item` sits in a restore recipe or documented temp-file cleanup.
2. **The catalogue cannot be faked** — `effects.MODULES` names 12 effects;
   `test_registry_is_complete_and_well_formed` fails while one is missing.
   **Hermetic tests** — `tests/conftest.py` blocks sockets/processes (testing.md).
3. **Hygiene** — no `inspect.getsource` test, no `unittest discover` runner, no
   hand-maintained facts table, no literal artifact names outside `effects/artifactnames.py`.

Say where each holds; claims must be specific.

## Step 4 — the decision chain against the live model (5 min)

Probe the club's clef endpoint — `POST <base-url>/v1/systemone` with a typed
question bundle, bearer `$TEZ_LITELLM_API_KEY` (endpoint: the `litellm` entry in
`scrim/llm_endpoints.py`; host/key env: `infrastructure-status.md`). Expect HTTP
200 with per-question `probabilities` (chat completions 500 by design). The client's batch budget
defaults to 16384 tokens (`clef.max_request_tokens`); an endpoint may enforce a lower physical
batch — an over-large request is refused with the endpoint's real count in its rejection.

Then the loop offline, one dry run (smoke config from `config.example.yaml`):

```bash
cd tlaloc
python3 -m tlaloc --dry-run --config /tmp/tlaloc-smoke.yaml --comp /tmp/tlaloc-smoke-comp \
  --state-dir /tmp/tlaloc-smoke-state run --cycles 3
python3 -c "import json;print([r['kind'] for r in map(json.loads,open('/tmp/tlaloc-smoke-state/events.jsonl'))])"
```

Check `events.jsonl`: decision rows with `source` + probabilities, `action` rows,
**no** `error`, **no** `clef_bundle_compact`/`clef_bundle_over_budget`. Off red01
the loop needs `--dry-run` (host guard).

## Step 5 — engine integration, without deploying (5 min)

```bash
cd ~/dev/dawgsec/tezcatlipoca
python3 -m pytest tests/red/test_tlaloc_ops.py -q     # expect: green
```

Then answer from the code: what the Compfile `red.*` block controls (and what is
not selectable); what the deploy pushes to red01 and what a dropped field means;
what teardown does with the red VM.

## Step 6 — verdict

```
VERDICT: ship-to-scrim | fix-first | does-not-meet-the-plan
VERIFIED: <step → the actual result you observed>
FINDINGS: <one per line: severity · file:line · what is wrong · evidence>
PLAN GAPS: <what docs/ promises that the code does not do>
UNVERIFIED: <what you could not check here, and what it would take>
```

---

## The live half (only after the human approves)

Deliberately not in the prompt above — it touches team boxes and needs red01, the
C2 and a scrim window: pull the engine at its pinned ref, confirm the C2 install +
`red/payloads/manifest.json`, run a smoke comp (`assume_breach: light`, LLM-free)
plan → deploy → run → destroy, then a first scrim (`assume_breach: full`). Exit
gates: [deploy.md](deploy.md) § Scrim checks.
