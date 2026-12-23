import os
import time
from pathlib import Path


def pause_at_boundary(ctx, phase):
    value = os.environ.get("TEZ_PAUSE_FILE", "")
    path = Path(value) if value else None
    if path is None or not path.exists():
        return
    ctx.state["paused_after_phase"] = phase
    ctx.save_state()
    print(f"\n  [||] Paused after phase {phase}/8 of '{ctx.comp_name}' — holding at the "
          f"boundary. Resume the run from the dashboard (or delete {path}) to continue.")
    while path.exists():
        time.sleep(1)
    ctx.state.pop("paused_after_phase", None)
    ctx.save_state()
    print(f"  [>>] Resumed after phase {phase}/8.")
