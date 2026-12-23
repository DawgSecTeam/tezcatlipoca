# Testing and verification

## Running

```bash
cd tlaloc                            # from the tezcatlipoca checkout root
python3 -m pytest tests -q           # the ONLY runner
python3 -m pytest tests -q -m "not net"     # offline-only (skips net-marked)
```

(Repo root: `python3 -m pytest tlaloc/tests -q`.) `unittest discover` is NOT a runner — it silently skips
pytest-only files. `pyproject.toml` pins `testpaths`, `pythonpath` and the `net`/`live` markers.

## What the suite proves

| file | proves |
|---|---|
| `test_core.py` | the gate (kill switch, ROE allowlist, POSIX + Windows lint, caps, retries), config + Compfile mapping + `at_min` conversion, World schema/comp refusal, digest cascade + never-drop set, intel (nakon, unmanaged excluded, blind fallback) |
| `test_policy.py` | ladder tiers, mercy rule, grace/caps/floor, unrecoverable unlocking, final window suspending gates, candidate determinism, question bundle + batch budget, restore detection |
| `test_decide.py` | act / arbiter / deterministic, arbiter bounded to the list, hold semantics, clef-down degradation, per-question theta, `score`/`noul` handling, batch budget (untrimmed at 16k, compact fallback, flagged never truncated, learn-and-retry-once), cooldown, replay |
| `test_effects.py` | the `execute()` template (kill switch, `ensure_target`, dry-run, `PolicyError` → failed result, `GuardrailError` propagates, ledger/artifact/restore bookkeeping, lint), registry contract, dry-run sweep, `recon`/`takedown`, artifact naming |
| `test_config_contract.py` | every `config.DEFAULTS` leaf is in `cli.CONFIG_CONTRACT`, every entry resolves, every config path an effect reads is declared |
| `test_c2.py` | the C2 client mapping, the planter (frozen payload, install record without a callback), `implant_channel`/`task_channel` preconditions + attribution |
| `test_integration.py` | the loop end to end on fakes, kill switch, error breaker, escalation, host guard, seed stages, report artifacts + file modes |

## Hermeticity and fakes

`tests/conftest.py` patches `subprocess.Popen`, `socket.create_connection` and `socket.socket.connect`
to raise — a test that dials a range address fails loudly (opt out with `@pytest.mark.net`).
`tests/helpers.py`: `FakeSSH`, `FakeC2`, `FakeSensors`, `make_ctx(tmp_path)` (real `World`/`Gate`/`EventLog`/intel)
+ `base_cfg()` + `make_intel()`; no `object.__new__`. `tests/fixtures/comp-min/`: 2 teams, web01/db01/dc01, an
`unmanaged` firewall, a pam-permit vuln, a scored port-only pin, a Compfile.

## Verified offline, still owed on a range

The suite proves the agent's logic, not live infrastructure: a live C2 (Sliver install, payload
freeze, DNAT; legacy Mythic), a real scrim through the engine, restore recipes on real boxes.

`python3 -m tlaloc --dry-run run --cycles 1` is the closest local end-to-end: a whole cycle, no box touched. Dry-run
short-circuits `run()` but not `check()`, so it shows which candidates the ROE rejects.
