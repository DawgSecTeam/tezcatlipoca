"""Run nakon deploy on the scoring engine and parse its structured result."""

import json
import os
import re
import shlex
import subprocess
import threading
import time

from common.constants import NAKON_DIR
from common.ssh_ops import _engine_opts
from nakonops.nakon_bundle_ops import build_nakon_bundle
from pathlib import Path


# A seen step line proves the plant started executing; from there a dead ssh session leaves the outcome unknown.
_STEP_LINE_RE = re.compile(r"\bstep \d+/\d+\b")

# First seconds' transport death = cold ssh (auth, handshake, staging): nothing ran, the 20 s retry is safe.
COLD_DEATH_WINDOW = 120


class NakonResult:
    def __init__(self, failed, machines):
        self.failed = failed
        self.machines = machines or []

    def __bool__(self):
        return not self.failed

    def failed_configs(self):
        out = {}
        for m in self.machines:
            bad = {s["name"] for s in m.get("steps", []) if s.get("rc") != 0}
            if m.get("error") and not m.get("steps"):
                bad = {"<machine failed before any step>"}
            if bad:
                out[m.get("name") or "?"] = bad
        return out


def _nothing_answered(machines):
    if not machines:
        return "no per-machine results were reported"
    ran = [m for m in machines if m.get("steps")]
    if ran:
        return None
    names = ", ".join(str(m.get("name") or m.get("ip") or "?") for m in machines[:6])
    return f"all {len(machines)} machine(s) ran zero steps ({names})"


def _machines_from_line(line):
    # The JSON is sometimes glued onto the status line or prefixed "[nakon] ".
    if '"machines"' not in line:
        return None
    idx = line.find("{")
    if idx < 0:
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(line[idx:])
    except ValueError:
        return None
    machines = parsed.get("machines")
    return machines if isinstance(machines, list) else None


def _nakon_hashing():
    """nakon's own canonical hashing (vendor/nakon), imported from the operator checkout."""
    import sys
    root = str(Path(__file__).resolve().parents[1] / NAKON_DIR)
    if root not in sys.path:
        sys.path.insert(0, root)
    from nakon.hashing import bundle_id, sha256_file, short
    return bundle_id, sha256_file, short


def _verify_bundle(bundle):
    """Refuse a bundle whose manifest does not describe its own content (F-057).

    The build records `tarball_sha256` and derives the directory name from `bundle_id`, but
    deploy trusted the manifest: a cached bundle poisoned on disk, or a cross-process build
    race (the builder's only lock is an in-process threading.Lock), planted unchanged.
    """
    path = Path(bundle)
    try:
        manifest = json.loads((path / "manifest.json").read_text())
    except (OSError, ValueError) as e:
        raise RuntimeError(f"nakon bundle {path} has no readable manifest.json: {e}") from e
    try:
        bundle_id, sha256_file, short = _nakon_hashing()
    except ImportError as e:
        raise RuntimeError(
            f"cannot verify nakon bundle {path}: vendor/nakon is not installed ({e})") from e
    try:
        plans = {plan_id: json.loads((path / entry["dir"] / "plan.json").read_text())
                 for plan_id, entry in manifest["plans"].items()}
        changed = [entry["tarball"] for entry in manifest["plans"].values()
                   if not (path / entry["tarball"]).is_file()
                   or sha256_file(path / entry["tarball"]) != entry["tarball_sha256"]]
        requests = {key: entry["plan_id"] for key, entry in manifest["requests"].items()}
    except (KeyError, OSError, ValueError) as e:
        raise RuntimeError(f"nakon bundle {path} is malformed: {e}") from e
    if changed:
        raise RuntimeError(
            f"nakon bundle {path}: tarball(s) {', '.join(changed)} do not match their "
            f"recorded sha256 — refusing to deploy a modified/poisoned bundle")
    if bundle_id(plans, requests) != manifest["bundle_id"]:
        raise RuntimeError(
            f"nakon bundle {path}: bundle_id does not recompute from its own plans and "
            f"request map — refusing to deploy a modified/poisoned bundle")
    if path.name != short(manifest["bundle_id"], 16):
        raise RuntimeError(
            f"nakon bundle {path}: directory name is not short(bundle_id, 16) — refusing "
            f"a bundle that does not sit at its content address")


def run_nakon(key, scoring_user, scoring_ip, bundle, config_path, only=None, timeout=2400,
              strict=True, jobs=1, run_tag=None):
    # jobs > 1 is safe because per-machine plant work in nakon is atomic.
    ssh_base = [
        "ssh", "-i", str(key), *_engine_opts(host=scoring_ip),
        f"{scoring_user}@{scoring_ip}",
    ]

    # paramiko is baked into the engine template, so this probes instead of installing — a pip
    # install mutated the engine's python mid-deploy and raced concurrent runs.
    probe = subprocess.run(ssh_base + ["sudo python3 -c 'import paramiko'"],
                           capture_output=True, timeout=60)
    if probe.returncode != 0:
        raise RuntimeError(
            f"engine {scoring_ip} cannot import paramiko for the remote nakon deploy: its "
            "template predates the bake — rebuild the engine template (phase 2)")

    if run_tag is None:
        run_tag = f"{Path(config_path).stem}-{time.strftime('%Y%m%d-%H%M%S')}"
    run_tag = re.sub(r"[^A-Za-z0-9._-]", "_", run_tag)
    tmp_dir = f"/tmp/nakon-{run_tag}"
    opt_dir = f"/opt/nakon/{run_tag}"

    # Every real bundle is the directory build_nakon_bundle returns (nakon needs the directory,
    # not an archive), so only an existing path is verified; a stray non-bundle fails at deploy.
    if Path(bundle).exists():
        _verify_bundle(bundle)

    # 0700/0600 below: bundle manifests carry box/admin passwords (F-054).
    subprocess.run(ssh_base + [f"rm -rf {tmp_dir} && mkdir -p -m 700 {tmp_dir}"],
                   check=True, timeout=60)

    subprocess.run(
        [
            "scp", "-i", str(key), *_engine_opts(host=scoring_ip),
            "-r",
            str(NAKON_DIR / "nakon"),
            str(bundle),
            str(Path(config_path).resolve()),
            f"{scoring_user}@{scoring_ip}:{tmp_dir}/",
        ],
        check=True, timeout=600,
    )
    # scp writes the source modes (0644/0755); make the staged config root-only before sudo.
    subprocess.run(ssh_base + [f"chmod -R go-rwx {tmp_dir} && "
                               f"find {tmp_dir} -type f -exec chmod 600 {{}} +"],
                   check=True, timeout=60)

    remote_config = shlex.quote(f"{opt_dir}/{Path(config_path).name}")
    only_args = ""
    if only:
        only_args = " --only " + " ".join(shlex.quote(name) for name in only)
    strict_arg = " --strict" if strict else ""
    jobs_arg = f" --jobs {int(jobs)}" if int(jobs) > 1 else ""

    setup_cmd = (
        f"sudo mkdir -p {opt_dir} && "
        f"sudo cp -r {tmp_dir}/. {opt_dir}/ && "
        # nakon deploy runs as root, so root-only 0700/0600 is enough for the plant.
        f"sudo find {opt_dir} -type d -exec chmod 700 {{}} + && "
        f"sudo find {opt_dir} -type f -exec chmod 600 {{}} +"
    )
    # No `cd {opt_dir}`: the staging dir is root-only (0700) while this shell is not, so entering
    # it failed (run-e1d455bf-run2). The staged tree also carries the nakon package the deploy run
    # imports, which the cd used to put on sys.path — PYTHONPATH replaces it (run-e1d455bf-run3).
    deploy_cmd = (
        f"sudo PYTHONPATH={opt_dir} python3 -m nakon deploy "
        f"--bundle {opt_dir}/{bundle.name} --config {remote_config}{only_args}{strict_arg}{jobs_arg}"
        " --json"
    )

    try:
        subprocess.run(ssh_base + [setup_cmd], check=True, timeout=300)
        failed_steps = []
        machines_json = None
        step_line_seen = False
        attempt_started = time.monotonic()
        outcome_unknown = False
        for attempt in range(1, 4):
            proc = subprocess.Popen(ssh_base + [deploy_cmd], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)

            def _pump():
                nonlocal machines_json, step_line_seen
                for line in proc.stdout:
                    print(line, end="")
                    if "FAILED" in line:
                        failed_steps.append(line.strip())
                    if _STEP_LINE_RE.search(line):
                        step_line_seen = True
                    parsed = _machines_from_line(line)
                    if parsed is not None:
                        machines_json = parsed

            pump = threading.Thread(target=_pump, daemon=True)
            pump.start()
            try:
                proc.wait(timeout=timeout)
            finally:
                pump.join(timeout=5)
            if proc.returncode == 0:
                nothing = _nothing_answered(machines_json)
                if nothing:
                    raise RuntimeError(
                        f"nakon deploy reported success but nothing was applied: "
                        f"{nothing}. rc=0 with no per-machine step results means the "
                        f"hosts never answered (or --only selected no machine) — "
                        f"treating that as a completed plant is what let the scale8 "
                        f"soak's pre-domain pass 'succeed' against machines that did not "
                        f"exist. Refusing to continue; check that the boxes are up and "
                        f"reachable, then re-run."
                    )
                return NakonResult(failed_steps, machines_json)
            if failed_steps or attempt == 3:
                break
            # A blind retry re-promotes already-promoted DCs — only cold deaths are retryable.
            if step_line_seen or time.monotonic() - attempt_started > COLD_DEATH_WINDOW:
                outcome_unknown = True
                print(f"\n  nakon ssh session died (rc={proc.returncode}) after "
                      f"the plant started — outcome unknown, NOT re-running "
                      f"(a blind re-run replants non-idempotent steps). Resume "
                      f"the phase: the resume probes real state and skips "
                      f"completed work.")
                break
            print(f"\n  nakon ssh session died rc=255 before any step ran — "
                  f"retry {attempt}/3 in 20s...")
            failed_steps = []
            machines_json = None
            step_line_seen = False
            attempt_started = time.monotonic()
            time.sleep(20)
        if failed_steps:
            print(f"\n  Nakon plant FAILED steps: {len(failed_steps)}")
            for line in failed_steps[:10]:
                print(f"    {line[:180]}")
        _preserve_failed_run(ssh_base, opt_dir, failed_steps)
        raise RuntimeError(
            f"nakon deploy failed rc={proc.returncode}"
            + (f" ({len(failed_steps)} FAILED steps above)" if failed_steps else "")
            + (f" — the reporting ssh died after the plant started, so the boxes' "
               f"real state is unknown: resume the phase instead of re-running "
               f"(the resume probes what actually planted)" if outcome_unknown else ""))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        try:
            # Scoped to THIS run's staging path, so a concurrent run's deploy survives.
            subprocess.run(ssh_base + [f"sudo pkill -9 -f '{opt_dir}' || true"],
                           timeout=30)
        except Exception:
            pass
        raise
    finally:
        # This run owns its staging dirs; only it removes them.
        try:
            subprocess.run(ssh_base + [f"rm -rf {tmp_dir} && sudo rm -rf {opt_dir}"],
                           check=False, timeout=60)
        except Exception:
            pass


def _preserve_failed_run(ssh_base, opt_dir, failed_steps, runner=None):
    # The per-machine .log is the ONLY record of why a step failed, and the finally deletes staging.
    if not failed_steps:
        return None
    run = runner or (lambda argv, timeout=90:
                     subprocess.run(argv, capture_output=True, text=True,
                                    timeout=timeout))
    keep = (f"/opt/nakon/failed-{opt_dir.rsplit('/', 1)[-1]}"
            f"-{time.strftime('%Y%m%d-%H%M%S')}")
    moved = run(ssh_base + [f"sudo mv {opt_dir} {keep} && "
                            f"sudo chmod -R go-rwx {keep}; test -d {keep}"])
    if moved.returncode != 0:
        print("  (failed-run logs could not be preserved — staging already gone)")
        return None
    print(f"  failed-run logs preserved on the engine at {keep} (root-only)")
    machines = []
    for line in failed_steps:
        m = re.search(r"\[([-\w.]+)\].*?(?:FAILED|failed)", line)
        if m and m.group(1) not in machines:
            machines.append(m.group(1))
    for machine in machines[:5]:
        # Root-only since F-054: the logs are read through sudo, never by making them public.
        read_logs = (f"for f in {keep}/*/runs/*/{machine}.log "
                     f"{keep}/runs/*/{machine}.log; do "
                     f'[ -f "$f" ] && echo "--- $f" && tail -n 50 "$f"; done | head -120')
        tail = run(ssh_base + [f"sudo bash -c {shlex.quote(read_logs)}"])
        text = (tail.stdout or "").strip()
        print(text[:4000] if text else
              f"  (no per-machine log for {machine} under {keep})")
    return keep


def _run_single_nakon_config(machine, configurations, key, scoring_user, scoring_ip, comp_dir,
                              tag, timeout=1800, strict=True):
    # The config file doubles as a done-marker (ADDS skips promotion when it exists): write .pending, rename on success.
    tmp_machine = {**machine, "configurations": configurations}
    final_path = comp_dir / f".nakon-domain-{tag}.json"
    pending_path = comp_dir / f".nakon-domain-{tag}.pending.json"
    pending_path.write_text(json.dumps({"machines": [tmp_machine]}, indent=2))
    os.chmod(pending_path, 0o600)
    bundle = build_nakon_bundle(pending_path)
    try:
        run_nakon(key, scoring_user, scoring_ip, bundle, pending_path,
                  only=[machine["name"]], timeout=timeout, strict=strict, run_tag=tag)
    except BaseException:
        pending_path.unlink(missing_ok=True)
        raise
    os.replace(pending_path, final_path)
