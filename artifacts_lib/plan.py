"""Target planning: what a run's artifacts are and where each comes from."""

from pathlib import Path

from .constants import SIDES, SKIPPED, UNRECOVERABLE
from .manifest import resolve_recorded


def _engine_ssh(comp_dir):
    # The engine outlives the range until the teardown's destructive steps, so its live-ops log
    # is collectable here. Its address comes from the deploy's own state document, never the
    # ambient profile (a cross-node profile copy would dial the wrong engine).
    try:
        from estate import config, state
        ip = (state.read_flat(comp_dir) or {}).get("engine_mgmt_ip")
        if not ip:
            return None
        return {"host": ip, "user": config.active().engine.username,
                "key": str(config.ssh_key_path())}
    except Exception:                                        # noqa: BLE001 - optional record
        return None


def plan_targets(manifest, *, comp_dir=None):
    agents = manifest.get("agents") or {}
    paths = manifest.get("paths") or {}
    targets = []

    red = agents.get("red") or {}
    if red.get("present"):
        targets.append({
            "name": "red01", "route": "scp-jump", "kind": "remote",
            "node": red.get("node"), "vmid": red.get("vmid"), "ssh": red.get("ssh") or {},
            "note": ("red01 is destroyed by the teardown's red step after this collection, so "
                     "a missing red report here is the last chance to have it"),
            "want": [
                # sudo-staged copies: the originals are 0600 root.
                {"remote": "/tmp/ba/report.md", "to": "evidence/red/",
                 "canonical": SIDES["red"]},
                {"remote": "/tmp/ba/restore-table.json",
                 "local": "evidence/red/restore-table.json"},
                {"remote": "/tmp/ba/manifest.json",
                 "local": "evidence/red/manifest.json"},
                {"remote": "/tmp/ba/events.jsonl",
                 "local": "evidence/red/events.jsonl"},
                {"remote": "/tmp/ba/world.json", "local": "evidence/red/world.json"},
                {"remote": "/tmp/ba/report-secrets.md",
                 "local": "evidence/red/report-secrets.md"},
                {"cmd": "sudo -n journalctl -u tlaloc --no-pager",
                 "local": "evidence/red/tlaloc-journal.log"},
            ],
        })
    else:
        targets.append({"name": "red01", "route": "scp-jump", "kind": "remote", "want": [],
                        "status": SKIPPED, "note": "no red agent in this run"})

    run_dir = resolve_recorded(paths.get("run_dir"), comp_dir)
    harness_want = [{"local_name": name} for name in
                    ("run.json", "T0.txt", "monitor.log", "watchdog.log", "scoreboard-state.jsonl",
                     "INTERACTION.md", "deploy.log", "verify.log", "evidence/alerts.jsonl",
                     "evidence/final-scoreboard.json", ".deploy-timings.jsonl")]
    if run_dir and Path(run_dir).is_dir():
        targets.append({"name": "harness", "route": "local", "kind": "local",
                        "root": str(run_dir), "to": "evidence/harness/",
                        "note": "the scrim harness run directory", "want": harness_want})
    else:
        targets.append({"name": "harness", "route": "local", "kind": "local", "root": run_dir,
                        "status": SKIPPED if not run_dir else UNRECOVERABLE, "want": [],
                        "note": ("no run dir recorded in the manifest" if not run_dir
                                 else f"recorded run dir {run_dir} no longer exists")})

    blue = agents.get("blue") or {}
    workdirs = [d for d in (resolve_recorded(w, comp_dir)
                            for w in (paths.get("blue_workdirs") or []))
                if d and d.is_dir()]
    if blue.get("present") and workdirs:
        for index, workdir in enumerate(workdirs):
            name = Path(workdir).name
            # One workdir claims canonical BLUE-TEAM.md; two claimants let a later collection flip which team is canonical.
            report_want = {"local_name": "REPORT.md"}
            if index == 0:
                report_want["canonical"] = SIDES["blue"]
            targets.append({
                "name": f"blue:{name}", "route": "local", "kind": "local",
                "root": str(workdir), "to": f"evidence/blue/{name}/",
                "note": "blue agent workdir (operator host, not a guest box)",
                "want": [
                    report_want,
                    {"local_name": "FINDINGS.md"},
                    {"local_name": "LOG.md"}, {"local_name": "NOTEBOOK.md"},
                    {"local_name": "feed.log"},
                ],
                "want_globs": [{"pattern": "sub*.md"}, {"pattern": "sub*.txt"},
                               {"pattern": "cycles/*"}, {"pattern": "submissions/*"}],
            })
    else:
        targets.append({"name": "blue", "route": "local", "kind": "local", "want": [],
                        "status": SKIPPED,
                        "note": ("no blue agent in this run" if not blue.get("present")
                                 else "blue agent present but no workdir was recorded")})

    if comp_dir:
        targets.append({"name": "comp", "route": "local", "kind": "local",
                        "root": str(comp_dir), "to": "evidence/harness/",
                        "note": "per-competition deploy sidecar",
                        "want": [{"local_name": ".deploy-timings.jsonl"}],
                        # written by portal_ops.teardown_portal when the comp ran the student portal
                        "want_globs": [{"pattern": "portal-access.log"}]})

    engine = resolve_recorded(paths.get("engine_evidence"), comp_dir)
    if engine and Path(engine).is_dir():
        targets.append({"name": "engine", "route": "local", "kind": "local", "root": str(engine),
                        "to": "evidence/engine/",
                        "note": "engine-side capture (scoreboard, injects, services)",
                        "want": [], "want_globs": [{"pattern": "*"}]})
    else:
        targets.append({"name": "engine", "route": "local", "kind": "local", "root": engine,
                        "want": [], "status": SKIPPED,
                        "note": ("no engine capture exists (the harness captures it before the "
                                 "scoring DB is destroyed)")})
    # The dead-man's switch: the healthcheck only logs, so a failed watchdog is invisible unless
    # its log/status come back with the run (F-039).
    engine_ssh = _engine_ssh(comp_dir) if comp_dir else None
    if engine_ssh:
        targets.append({"name": "engine-host", "route": "scp-jump", "kind": "remote",
                        "ssh": engine_ssh,
                        "note": "the engine's live-ops healthcheck (FAIL lines + last status)",
                        "want": [
                            {"remote": "/var/log/range-healthcheck.log",
                             "local": "evidence/engine/range-healthcheck.log"},
                            {"remote": "/var/log/range-healthcheck.status",
                             "local": "evidence/engine/range-healthcheck.status"},
                        ]})
    return targets


def want_label(want):
# A stable id for a wanted item — the key the second teardown run matches on.
    return (want.get("remote") or want.get("local_name") or want.get("cmd")
            or want.get("pattern"))
