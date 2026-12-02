"""SIGTERM ends tlaloc's loop promptly and writes report.md before exiting."""

import os
import signal
import threading
import time
from pathlib import Path

from tlaloc.ctx import Ctx
from tlaloc.events import EventLog
from tlaloc.intel import load_intel
from tlaloc.run import Loop
from tlaloc.state import World


def test_sigterm_wakes_sleep_and_flushes_report(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    from tlaloc.config import DEFAULTS
    import copy
    cfg = copy.deepcopy(DEFAULTS)
    cfg["run"].update({
        "state_dir": str(state_dir),
        "host_guard": False,
        "decision_window_min": 10,
        "endgame_cycle_min": 1.0,
        "jitter_pct": 0,
        "error_halt_after": 3,
    })
    cfg["red"]["assume_breach"] = "off"
    cfg["red"]["duration_min"] = 120
    world = World(state_dir / "world.json")
    log = EventLog(state_dir / "events.jsonl")
    (tmp_path / "boxes.json").write_text("[]")
    (tmp_path / "teams.json").write_text("{}")
    intel = load_intel(tmp_path)
    ctx = Ctx(cfg=cfg, world=world, log=log, intel=intel, gate=None, ssh=None,
              comp="test", dry_run=True)
    loop = Loop(ctx, reports_dir=state_dir)
    loop.step = lambda: {"ok": True}

    def send_sig():
        time.sleep(0.15)
        os.kill(os.getpid(), signal.SIGTERM)

    t = threading.Thread(target=send_sig, daemon=True)
    t.start()
    t0 = time.monotonic()
    res = loop.run()
    elapsed = time.monotonic() - t0
    t.join(timeout=2)

    assert elapsed < 5.0, f"SIGTERM did not wake sleep promptly ({elapsed:.1f}s)"
    assert res["stopped"] is True
    assert (state_dir / "report.md").is_file()
    kinds = [e["kind"] for e in log.read()]
    assert "event_end" in kinds
    assert "run_end" in kinds
