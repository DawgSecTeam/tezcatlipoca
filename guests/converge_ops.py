import json
from pathlib import Path

from common.constants import PER_MACHINE_NAKON_BUDGET
from common.timing import timed
from nakonops.nakon_bundle_ops import build_nakon_bundle
from nakonops.nakon_run_ops import run_nakon

MAX_RECORDED_FAILURES = 40


def stage_machines(path):
    return json.loads(Path(path).read_text())["machines"]


def run_stage(path, machines, *, ssh_key, scoring_user, scoring_ip, jobs,
              strict=False, label=None, only=None, comp_dir=None, timeout=None,
              bundle=None):
    if only is not None:
        machines = [m for m in machines if m["name"] in set(only)]
    if not machines:
        return None
    budget = timeout or max(2400, PER_MACHINE_NAKON_BUDGET * len(machines))
    stage = label or Path(path).stem.lstrip(".")
    bundle = bundle or build_nakon_bundle(path)
    with timed(comp_dir, stage, "nakon", f"x{len(machines)}") if comp_dir else _null():
        return run_nakon(ssh_key, scoring_user, scoring_ip, bundle, path,
                         only=[m["name"] for m in machines], timeout=budget,
                         strict=strict, jobs=jobs)


def merge_failures(state, result, stage):
    if not result or not result.failed:
        return
    merged = list(state.get("nakon_failed_steps") or [])
    merged += [f"{stage}: {line}" for line in result.failed]
    seen = set()
    state["nakon_failed_steps"] = [x for x in merged if not (x in seen or seen.add(x))][
        :MAX_RECORDED_FAILURES]


def record_coverage(state, stage_machines, result):
    failed = result.failed_configs()
    cov = state.setdefault("plant_coverage_failed", {})
    if not failed:
        for machine in stage_machines:
            cov.pop(machine["name"], None)  # a recovered config must not keep the gate red
        return
    for machine in stage_machines:
        bad = failed.get(machine["name"])
        if not bad:
            cov.pop(machine["name"], None)
            continue
        if bad == {"<machine failed before any step>"}:
            bad = {(c if isinstance(c, str) else c["name"])
                   for c in machine["configurations"]}
        cov[machine["name"]] = sorted(set(cov.get(machine["name"]) or []) | set(bad))


def record_stage(state, machines, result, save_state, stage):
    """Merge the tally and re-record plant coverage; always saves — a green pass may have CLEARED a stale failure, and an unsaved clear leaves verify's coverage gate red."""
    merge_failures(state, result, stage)
    record_coverage(state, machines, result)
    save_state()


def record_clean_coverage(ctx):
    ctx.state.setdefault("plant_coverage_failed", {})
    ctx.state.setdefault("nakon_failed_steps", [])
    ctx.save_state()


class _null:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
