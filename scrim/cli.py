"""Deploy, verify, and run an agent-manned red-vs-blue scrim end to end."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from config.config_ops import write_state
from quotient.lifecycle_ops import start_engine_clock
from scrim import blue_agent
from scrim import blue_watchdog
from scrim import core
from scrim import event_run
from scrim import fire_test
from scrim import inject_sync
from scrim import telemetry_ensure
from scrim import lock_ops
from common import procs
from scrim import red_link
from scrim import red_stage
from scrim import red_c3rberus
from scrim import run_manifest
from scrim import staging
from scrim import test_folder
from scrim.core import log
from common.comp_paths import resolve_comp_dir
from common.utils import valid_comp_name


def hold_sleep_off():
    """Hold the operator's machine awake for the run, re-exec'ing once under the blocker.

    An idle suspend freezes the harness mid-stage and the box's ssh dies under it: run29's
    two-hour c2-prep was reported failed 16 minutes after the command had finished, because
    the operator's laptop slept (KDE PowerDevil) and red01 reset the dead channel. Every
    child inherits the inhibitor, so one re-exec covers the whole stage sequence.
    """
    if os.environ.get("TEZ_SLEEP_HELD") or not shutil.which("systemd-inhibit"):
        return
    probe = ["systemd-inhibit", "--what=sleep", "--mode=block", "--who=tezcatlipoca",
             "--why=probe", "true"]
    if subprocess.run(probe, capture_output=True).returncode != 0:
        return  # no logind/polkit here: a refused hold must not take the run with it
    os.environ["TEZ_SLEEP_HELD"] = "1"
    os.execvp("systemd-inhibit", ["systemd-inhibit", "--what=sleep", "--mode=block",
                                  "--who=tezcatlipoca", "--why=a scrim is running",
                                  sys.executable, *sys.argv])


def main():
    # evidence files, jars and logs must be private regardless of the operator's umask
    os.umask(0o077)
    # the harness's IN-PROCESS paths (teardown runner, compworld) read config from this env, not the deploy child's
    from dotenv import load_dotenv
    load_dotenv(core.REPO / ".env")
    # active() snapshots the environment on first use, and importing the modules above can
    # already have done so — a later load cannot patch that snapshot (run-e1d455bf-run8: a
    # --skip-deploy run died at red staging with "config 'proxmox.endpoint' is not set").
    from estate import config as estate_config
    estate_config.reset()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--competition", required=True, help="competition name (resolved under the "
                   "comps root: TEZ_COMPETITIONS_ROOT, else ../tezcatlipoca-competitions, "
                   "else competitions/)")
    p.add_argument("--comp-dir", dest="comp_dir", default=None,
                   help="path to the competition's dir (wins over --competition resolution)")
    p.add_argument("--nodes", default=None,
                   help="path to this run's node list (the nodes.json schema); forwarded to the "
                        "deploy stage so the range lands on the listed hosts, not the profile's")
    p.add_argument("--platform", dest="platform", default=None,
                   choices=["proxmox", "gcp"],
                   help="estate backend the range deploys onto (proxmox|gcp); default: the "
                        "platform recorded in the competition's state document (proxmox when "
                        "unrecorded) — passing it OVERRIDES the record")
    p.add_argument("--scoring-vmid", dest="scoring_vmid", type=int, default=None,
                   help="this run's scoring-engine VMID, forwarded to the deploy stage; give "
                        "each concurrent range on a shared node its own so the engines differ")
    p.add_argument("--team-identifiers", dest="team_identifiers", default=None,
                   help="this run's team identifier block (subnet ids), forwarded to the deploy "
                        "stage; a concurrent range on the same node needs a non-overlapping one")
    p.add_argument("--engine-mgmt-ip", dest="engine_mgmt_ip", default=None,
                   help="this run's engine management IP, forwarded to the deploy stage; a "
                        "concurrent range on the same node cannot share one")
    p.add_argument("--new", help="author competitions/<NAME> from --from-template first")
    p.add_argument("--from-template", default=None)
    p.add_argument("--teams", type=int, default=2)
    p.add_argument("--duration-min", type=int, default=90)
    # A real incident cycle costs 20-30 min on the club's endpoint (docs/rehearsal-gates.md), so
    # the 600 s knob cuts every cycle before it can log, restore or submit. Per-run override.
    p.add_argument("--blue-concurrency", dest="blue_concurrency", type=int, default=None,
                   help="how many blue cycles may run at once against one endpoint+model "
                        "(a backend serving N sessions concurrently wants N; default 1 "
                        "serialises them, which is what a llama.cpp slot needs)")
    p.add_argument("--cycle-timeout", dest="cycle_timeout", type=int, default=None,
                   help="seconds per blue cycle (default: knobs.cycle_timeout, 600)")
    p.add_argument("--blue-model", default="k2", help="gateway model for blue agents")
    p.add_argument("--red-model", default="k2", help="gateway model for red")
    p.add_argument("--enable-red-llm", action="store_true",
                   help="allow the local red LLM to author commands; clef stays the "
                        "decision layer and the deterministic policy remains the fallback")
    p.add_argument("--reasoning-effort", default="",
                   help="reasoning effort sent to the LLM (GPT-5.x/o-series only — "
                        "the local qwen endpoints 500 on it); pass e.g. 'minimal' "
                        "for cloud reasoning models")
    p.add_argument("--llm-base-url", default="https://litellm.dawgsec.com/v1")
    p.add_argument("--blue-base-url", default=None,
                   help="LLM base URL for blues only (defaults to --llm-base-url); "
                        "e.g. the local qwen endpoint http://100.64.0.9:8080/v1")
    p.add_argument("--blue2-base-url", default=None,
                   help="separate LLM base URL for team2's blue (default: same as --blue-base-url)")
    p.add_argument("--blue2-model", default=None,
                   help="model for team2's blue when --blue2-base-url is set")
    # default None lets the resolver consult the comp's own reservation (Compfile red01_ip)
    p.add_argument("--red-ip", default=None,
                   help="red01 IP on the cluster; empty resolves the comp's own reservation "
                        "(Compfile red01_ip), else selects one from the red band")
    p.add_argument("--red-vmid", type=int, default=None,
                   help="red01 vmid when the derived slot collides")
    p.add_argument("--red-tunnel", choices=["auto", "on", "off"], default="auto",
                   help="reverse-SSH tunnel so red01 can reach a local LLM endpoint "
                        "(auto = on for non-openrouter endpoints)")
    p.add_argument("--skip-deploy", action="store_true", help="competition already at phase 7")
    p.add_argument("--allow-live-range", action="store_true", dest="allow_live_range",
                   help="drive a range whose state records a live or ended event, destroying "
                        "that event's clock/injects/range (never on a real event)")
    p.add_argument("--resume-event", action="store_true", dest="resume_event",
                   help="the driver died mid-event: skip staging entirely and re-run the blue "
                        "feeds + monitor + capture + teardown from the T0 recorded in "
                        "run_dir/T0.txt (red keeps running on red01 regardless)")
    p.add_argument("--from-phase", dest="resume", type=int, default=None,
                   help="resume create-competition at this phase")
    p.add_argument("--force-resume", action="store_true", dest="force_resume",
                   help="with --resume-event: proceed even when too little of the event "
                        "window is left for a single useful cycle (capture + teardown only)")
    p.add_argument("--keep-range", action="store_true", help="skip destroy-competition at teardown")
    p.add_argument("--keep-templates", action="store_true", dest="keep_templates",
                   help="teardown normally (team boxes, engine, bridges, red01) but KEEP the "
                        "golden + engine templates, so the next run of this competition reuses "
                        "the exact artifacts this practice run tested instead of rebuilding them")
    p.add_argument("--run-dir", default=None)
    p.add_argument("--blue-watchdog", action="store_true", dest="blue_watchdog",
                   help="run a non-LLM loop that re-unmasks/starts stopped scored Linux units every "
                        f"{blue_watchdog.WATCHDOG_INTERVAL}s — keeps availability up through a blue-agent API outage")
    p.add_argument("--allow-gate-fail", dest="allow_gate_fail", default="",
                   help="comma-separated verify gate labels that may FAIL at the authoritative "
                        "pre-T0 verify without refusing the event (e.g. telemetry,injects) — "
                        "use for known-benign drift, never as a habit")
    args = p.parse_args()
    args.blue_base_url = args.blue_base_url or args.llm_base_url
    # The standing value lives in the engine env the dashboard copies into every worktree
    # (.env), so a backend's session count is config, not a flag on each submit — and it
    # works without restarting the dashboard to forward the argument.
    args.blue_concurrency = int(args.blue_concurrency
                                or os.environ.get("TEZ_BLUE_CONCURRENCY") or 1)

    for nm in (args.competition, args.new):
        if nm and not valid_comp_name(nm):
            sys.exit(f"invalid competition name {nm!r} — use [a-z0-9._-], no path separators.")

    comp = resolve_comp_dir(args.competition, args.comp_dir)
    if args.resume_event:
        if not comp.is_dir():
            # resolve_run_dir creates the comp dir — a typo must not mint one for a run that cannot exist
            sys.exit(f"no such competition: {comp}")
        lock_ops.acquire_scrim_lock(comp)
        # the run dir recorded in test.json is authoritative — a resume never forks the evidence
        run_dir, test_dir = test_folder.resolve_run_dir(comp, args)
        log(f"test folder: {test_dir}")
        manifest = run_manifest.load_manifest(run_dir)
        run_manifest.resume_intent(args, manifest)
        t0 = None
        t0_file = run_dir / "T0.txt"
        if t0_file.exists():
            rec = json.loads(t0_file.read_text().strip())
            t0 = float(rec["t0"])
            args.duration_min = int(rec.get("duration_min") or args.duration_min)
        elif manifest.get("t0"):
            t0 = float(manifest["t0"])
            args.duration_min = int(manifest.get("duration_min") or args.duration_min)
        args.run_dir = str(run_dir)
        if t0 is None:
            where = f" (manifest phase={manifest.get('phase')!r})" if manifest else ""
            sys.exit(f"--resume-event: no event clock in {run_dir} (T0.txt and run.json "
                     f"t0 both missing){where} — the run never reached T0, so there is no "
                     f"event to resume. Re-stage with --skip-deploy instead.")
        remaining = args.duration_min - (time.time() - t0) / 60
        refusal = run_manifest.resume_refusal(remaining, force=args.force_resume)
        if refusal:
            sys.exit(refusal)
        # The state says live when the driver died mid-event; the run-dir T0 is what proves
        # this resume belongs to THAT T0 (a foreign live event's is different).
        lock_ops.refuse_live_event(comp, allow=args.allow_live_range, run_t0=t0)
        lock_ops.acquire_range_engine_lock(comp)
        log(f"RESUME: re-entering stage_run at T+{int((time.time() - t0) / 60)}min "
            f"({remaining:.0f}min left; keep_range={args.keep_range}, "
            f"keep_templates={args.keep_templates}, "
            f"watchdog={args.blue_watchdog} from the manifest)")
        creds = staging.creds_from_files(comp)
        creds["RUN_DIR"] = args.run_dir
        run_manifest.record_phase(run_dir, args, "event-resumed", t0=t0)
        failure = event_run.run_event_and_finish(args, creds, t0)
        log("DONE — resumed event captured and torn down")
        if failure:
            sys.exit(f"FAILED: {failure}")
        return
    if args.new:
        args.competition = args.new
        comp = resolve_comp_dir(args.new, args.comp_dir)
        staging.stage_author(args)
    if not (comp / "Compfile").exists():
        sys.exit(f"no such competition: {comp}")
    lock_ops.acquire_scrim_lock(comp)
    # A scrim of a range whose state records a live/ended event is the F-075 destructive case.
    lock_ops.refuse_live_event(comp, allow=args.allow_live_range)
    if args.skip_deploy:
        # No deploy child runs, so this scrim takes the engine lock itself; a full deploy's
        # create-competition child takes it and a parent holding it would refuse the child.
        lock_ops.acquire_range_engine_lock(comp)

    run_dir, test_dir = test_folder.resolve_run_dir(comp, args)
    run_dir.mkdir(parents=True, exist_ok=True)
    args.run_dir = str(run_dir)
    log(f"run dir: {run_dir}")
    log(f"test folder: {test_dir}")
    # stage_author predates the run dir; re-record so the dashboard's stage list opens with `author`
    if args.new:
        run_manifest.record_phase(run_dir, args, "author")

    if not args.skip_deploy:
        run_manifest.record_phase(run_dir, args, "deploy")
        staging.stage_deploy(args, comp)
        # stage_deploy renames the report folder to the deploy's run id; follow it.
        run_dir = Path(args.run_dir)
        test_dir = Path(args.test_dir or args.run_dir)
    creds = staging.creds_from_files(comp)
    staging.check_co_tenancy(args, comp)
    creds["RUN_DIR"] = args.run_dir
    log(f"engine {creds['ENGINE_IP']}, teams {[(k, v['identifier']) for k, v in json.loads((comp / 'teams.json').read_text()).items()]}")

    if not (comp / "packet.md").exists():
        log("packet.md missing — generating")
        procs.run([core.local_python(), "generate-packet.py", str(comp)], cwd=core.REPO, timeout=120)

    # The pre-T0 fire test must see a quiet range: a freshly deployed range's phase 7 starts
    # the red loop, and a reused one (--skip-deploy) is still attacking. stage_red restarts
    # it at T0.
    red_link.stop_red_director(args)
    # A4: the comp's forwarder wiring (if it ships telemetry.ensure.sh) runs HERE — red is
    # stopped, and the pre-T0 telemetry gate measures the result before committing the event.
    telemetry_ensure.run_if_declared(args, comp)
    run_manifest.record_phase(run_dir, args, "verify")
    fire_test.stage_verify(args, comp, creds)
    run_manifest.record_phase(run_dir, args, "blues")
    blue_agent.preflight_blue_models(args)
    blue_agent.stage_blues(args, comp, run_dir, creds, time.time())

    red_setup_started = time.time()
    # marker BEFORE stage_red: red01 deploys take tens of minutes; a death in there must leave a resume marker
    run_manifest.record_phase(run_dir, args, "red")
    red_stage.stage_red(args, comp, creds, run_dir)
    # The platform's operator agent (workdir + access) stages beside tlaloc; its
    # feed thread starts with the event, like the blue ones.
    args.red_c3rberus = red_c3rberus.stage_operator(args, comp, run_dir)
    # Start red at T0 so its opening cycle doesn't hit services before blue's first turn.
    red_link.start_red_director(args)
    t0 = time.time()
    # Start the scoring engine clock at T0 (preflight checks don't record rounds).
    if start_engine_clock(comp, getattr(args, "engine_ip", None)):
        raise RuntimeError("the scoring engine's clock did not start — nothing would score")
    write_state(run_dir / "T0.txt", {"t0": t0, "duration_min": args.duration_min})
    run_manifest.record_phase(run_dir, args, "event", t0=t0)
    log(f"T0 — event clock starts now (red setup took {(t0 - red_setup_started) / 60:.0f} min, "
        f"outside scored time)")
    inject_sync.reanchor_injects(args, comp, creds)

    failure = event_run.run_event_and_finish(args, creds, t0)
    test_dir = getattr(args, "test_dir", None) or run_dir
    log(f"DONE — reports + evidence in {test_dir}; REPORT.md there needs its judgement "
        f"sections filled, then: python3 test-artifacts.py verify {args.competition} "
        f"{Path(test_dir).name} --seal")
    if failure:
        sys.exit(f"FAILED: {failure}")
