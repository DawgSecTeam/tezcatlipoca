"""Run per-comp `telemetry.ensure.sh` while red is stopped before pre-T0 verify."""

import os
from pathlib import Path

from common import procs
from scrim import core
from scrim.core import log


def run_if_declared(args, comp):
    script = Path(comp) / "telemetry.ensure.sh"
    if not script.exists():
        return None
    log(f"telemetry ensure: {script.name} — running with red stopped; the pre-T0 gate "
        f"measures what this leaves behind")
    env = dict(os.environ, TEZ_COMP_DIR=str(comp), TEZ_RUN_DIR=str(args.run_dir or ""))
    r = procs.run(["bash", str(script)], cwd=core.REPO, env=env, timeout=1800,
                  check=False, tail=15)
    if r.returncode != 0:
        raise RuntimeError(
            f"telemetry ensure script failed (rc={r.returncode}): "
            f"{(r.stderr or r.stdout or '')[-300:]} — the telemetry gate cannot pass "
            f"without it; fix {script.name} or remove the declaration")
    log("telemetry ensure: complete")
    return r
