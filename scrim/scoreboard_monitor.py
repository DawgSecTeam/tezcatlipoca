import json
import time
from pathlib import Path

from scrim import core
from scrim import llm_probe
from scrim import quotient_api
from scrim import red_link
from scrim.core import log
from scrim.runfiles import SCOREBOARD_STATE


def _cred_team_names(args, creds):
    return [f"team{i}" for i in range(1, args.teams + 1) if f"TEAM{i}_PW" in creds]


def monitor_loop(args, creds, t0, stop):
    sb_path = Path(args.run_dir) / SCOREBOARD_STATE
    teams = _cred_team_names(args, creds)
    while not stop.is_set() and (time.time() - t0) < args.duration_min * 60:
        parsed, texts = {}, {}
        for t in teams:
            try:
                parsed[t] = quotient_api.parsed_status(creds, t)
                texts[t] = quotient_api.render_status(parsed[t])
            except Exception as e:
                texts[t] = f"scoreboard unreachable ({type(e).__name__}: {e})"
        t_plus = int(time.time() - t0)
        if parsed:
            rec = {"t_plus_sec": t_plus, "wallclock": core.now_iso(),
                   "teams": parsed}
            with sb_path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        with (Path(args.run_dir) / "monitor.log").open("a") as f:
            f.write(f"\n#### T+{t_plus // 60}min {time.strftime('%H:%M')}\n" +
                    "\n".join(f"{t}:\n{s}" for t, s in texts.items()))
        # only a written record is a snapshot: run30 lost the engine at T+162 and this line
        # kept claiming success for 80 minutes, leaving the gap invisible until capture.
        log("monitor snapshot written" if parsed else
            f"WARNING: no snapshot written — scoreboard unreachable: "
            f"{next(iter(texts.values()), 'no teams')}")
        if red_link.pull_red_snapshot(args, f"T+{t_plus // 60:03d}"):
            log("red events.jsonl snapshot pulled")
        else:
            # the guest path failed; name the out-of-band signal, or "red is dead" and "the
            # path to red is dead" stay indistinguishable
            log(f"WARNING: red events.jsonl snapshot unavailable — out-of-band: "
                f"{red_link.red_liveness(args)}")
        llm_probe.red_llm_watch(args, t_plus)
        stop.wait(core.MONITOR_INTERVAL)
