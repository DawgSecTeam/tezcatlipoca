"""tlaloc evidence collection, manifest reading, and verdict rendering."""

import io
import json
import subprocess
import tarfile
import time
from pathlib import Path

from red.tlaloc_config import INTEL_DIR, STATE_DIR, TLALOC_REPO, red_block, validate_red_block

VERDICT_FILES = ("restore-table.json", "report.md", "audit.jsonl",
                 "events.jsonl")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _seeded_boxes(manifest_path):
    try:
        data = json.loads(Path(manifest_path).read_text())
    except (OSError, ValueError):
        return 0
    return sum(1 for rec in (data.get("boxes") or {}).values()
               if (rec or {}).get("stages"))


def pull_manifest(ssh_key, red_ip, comp_dir, *, runner=None):
    from red import tlaloc_ops
    dest = Path(comp_dir) / "red"
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "manifest.json"
    proc = tlaloc_ops._ssh_run(ssh_key, red_ip, f"sudo -n cat {INTEL_DIR}/red/manifest.json",
                               runner=runner, timeout=120)
    if getattr(proc, "returncode", 1) == 0 and getattr(proc, "stdout", ""):
        target.write_text(proc.stdout)
        return {"path": str(target)}
    raise RuntimeError(f"the agent wrote no seed manifest at {INTEL_DIR}/red/manifest.json "
                       f"({tlaloc_ops._tail(proc)})")


def pull_evidence(ssh_key, red_ip, dest, *, runner=None, timeout=300):
    from red import tlaloc_ops
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    remote = f"sudo -n tar -czf - -C {STATE_DIR} ."
    proc = subprocess.run(tlaloc_ops.ssh_argv(ssh_key, red_ip, remote),
                          capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"pulling red01's state failed: "
                           f"{(proc.stderr or b'').decode(errors='ignore')[-300:]}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dest, filter="data")
    manifest = Path(dest) / "manifest.json"
    if not manifest.exists():
        mproc = tlaloc_ops._ssh_run(ssh_key, red_ip, f"sudo -n cat {INTEL_DIR}/red/manifest.json",
                                    runner=runner, timeout=120)
        if getattr(mproc, "returncode", 1) == 0 and getattr(mproc, "stdout", ""):
            manifest.write_text(mproc.stdout)
    write_verdict(dest)
    return {"dir": str(dest), "files": sorted(p.name for p in dest.iterdir())}


def collect_evidence(red_state_dir, evidence_dir, *, copy=None):
    import shutil
    copy = copy or shutil.copy2
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    pulled = {}
    for name in VERDICT_FILES + ("manifest.json",):
        source = Path(red_state_dir) / name
        if source.exists():
            target = evidence_dir / name
            copy(source, target)
            pulled[name] = str(target)
    return pulled


def red_verdict(evidence_dir, *, engine="tlaloc"):
    """The red verdict the dashboard consumes; coverage is the engine's job, not this."""
    evidence_dir = Path(evidence_dir)
    table_path = evidence_dir / "restore-table.json"
    verdict = {"engine": engine, "generated_at": _now(), "entries": 0,
               "commands": 0, "summary": {}, "restore_table": None,
               "report": None}
    if table_path.exists():
        try:
            table = json.loads(table_path.read_text())
        except ValueError:
            table = {}
        verdict["summary"] = table.get("summary") or {}
        verdict["entries"] = len(table.get("entries") or [])
        verdict["commands"] = len(table.get("commands") or [])
        verdict["restore_table"] = str(table_path)
    report = evidence_dir / "report.md"
    if report.exists():
        verdict["report"] = str(report)
    return verdict


def write_verdict(evidence_dir, *, engine="tlaloc", out=None):
    verdict = red_verdict(evidence_dir, engine=engine)
    target = Path(out) if out else Path(evidence_dir) / "verdict.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(verdict, indent=2))
    verdict["path"] = str(target)
    return verdict


def status(comp_dir):
    from red import red01_ops
    block = red_block(comp_dir)
    return {"engine": "tlaloc", "block": block,
            "problems": validate_red_block(block),
            "agent": str(TLALOC_REPO), "identity": red01_ops.recorded_identity(comp_dir)}
