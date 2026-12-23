# Automated test artifacts — one folder per run under the competition

Every automated test run (a scrim, a soak, a canary, a plain integration deploy) leaves a standard folder of reports and evidence under the competition it tested, and teardown collects it **before** it destroys anything — the red report and the blue logs live on machines that are about to be gone. Implemented in the [artifacts_lib/](../artifacts_lib/) package behind the thin [artifacts_lib/artifacts_ops.py](../artifacts_lib/artifacts_ops.py) facade (the stable API: callers and tests patch names there); module map: [internals.md](internals.md#artifacts_lib).

## Layout and key

`competitions/<comp>/.automated-tests/<key>/` holds `test.json` (identity, intent, phases, verdict, writeup status), `collection.json` (what was pulled, from where, sha256, per-target status), `RED-TEAM.md`, `BLUE-TEAM.md`, `REPORT.md` and `evidence/` per the manifest in `artifacts_lib/plan.py`; `index.json` rolls up every test in the competition. Red's root-owned files are staged through `/tmp/ba` on red01 before scping.

**The key is the run id**: `run-<8hex>`, minted once per competition directory, persisted in the state document, stamped on every VM as an ownership tag, and required by every destruction path — so the artifact folder and the VMs it describes share one identity. A state document with no run id gets `untagged-<deploy timestamp>` (`artifacts_lib/paths.py::test_key`), so re-running teardown does **not** create a second folder.

The whole tree is **gitignored, with no publish path** (guarded by `test_no_test_artifact_is_tracked`) — these files quote flags, credentials and inject answers by construction. A recommendation leaves this folder by being written into [known-issues.md](known-issues.md) or a fixes plan, never by adding the artifact to git.

## Who writes what

- `run-agent-scrim.py` creates the folder at run start and collects + generates the verdict **before** the red step destroys red01.
- `destroy-competition.py` is the safety net: it captures the engine's final scoreboard when the harness never did, and collects right after the confirmation prompt, before its first destructive call. Its `--team` mode is the exception: a mid-event team removal has no artifact step; the removal is recorded in the state document's `deleted_teams` and in `teams.json`.
- `scrim-report.py` writes `INTERACTION.md`; its verdict folds into `test.json` verbatim (`artifacts_lib/verdict.py`). A human or agent writes `REPORT.md`'s judgement sections.

Collection **warns and proceeds** — a dead box never blocks a destroy, and there is deliberately no gate. A `failed` transfer is retried once; `unreachable`/`unrecoverable` sources are not; what is still lost is printed as a `verify_clean` note at the end of the destroy. `collection.json` records one status per wanted item from the closed set in `artifacts_lib/constants.py` (`STATUSES`; the warning-producing subset is `LOST`): `absent` is a claim about a box (the source answered, the file genuinely is not there), `failed` means the transfer broke, `unreachable`/`unrecoverable` are about the source. Losses are restated in the affected document as a stub and listed in the report's *Not verified / caveats*; `not-collected` is a canonical document's stub status (sources exist, nobody ran the collector), not a collection record.

## Reading a test

```bash
python3 test-artifacts.py list <comp>                  # every test in the competition
python3 test-artifacts.py show <comp> <key>            # identity, collection, problems
python3 test-artifacts.py plan <comp> <key>            # what collection would attempt, and why
python3 test-artifacts.py verify <comp> <key>          # re-hash everything; --seal when done
python3 test-artifacts.py collect <comp> <key>         # retry a failed pull by hand
python3 test-artifacts.py archive <comp> --all         # copy outside the repo (worktrees)
```

`REPORT.md` leads with the machine verdict, then environment, timeline, cost, a seeded incident table, red and blue narratives, and two fixed recommendation headings. Machine sections are filled by teardown; judgement sections are marked `<!-- TODO(author) -->` and `test.json.writeup.status` stays `needs-writeup` until `test-artifacts.py verify --seal` confirms them filled and re-hashes the collection. A second teardown never overwrites a written report.

## Durability

The competition dir is per-worktree, and practice runs must happen in a throwaway worktree ([AGENTS.md](../AGENTS.md)), so the folder is copied outside the repo — `${TEZ_ARTIFACTS_ARCHIVE:-~/.tezcatlipoca/automated-tests}/<comp>/<key>/` — automatically when teardown detects a linked worktree, and again when the write-up is sealed. **Archive before `git worktree remove`.**

## What it does not do

No engine submission bodies (the capture is what the harness dumped before the scoring DB died); no bare-deploy stdout (a bare `create-competition.py` leaves console scrollback only — see [e2e-testing.md](e2e-testing.md)); no opinion about the run (success is the interaction score and the gates in [rehearsal-gates.md](rehearsal-gates.md), which the folder reports but does not redefine).
