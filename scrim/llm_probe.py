import json
import time
from pathlib import Path

from scrim import core
from scrim import red_link
from scrim.core import log
from scrim.runfiles import ALERTS_FILENAME


# consecutive probes (MONITOR_INTERVAL apart) before rescuing red: one blip must not drop
# a tunnel red is mid-decision on, but silence this long is already an outage
RED_LLM_FAIL_THRESHOLD = 3

_llm_watch = {}


def alerts_path(run_dir):
    return Path(run_dir) / "evidence" / ALERTS_FILENAME


# durable: a lone log() line scrolls away and the post-hoc report never reads it
def write_alert(run_dir, kind, detail, **fields):
    path = alerts_path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": core.now_iso(), "kind": kind, "detail": detail,
           **fields}
    with path.open("a") as f:
        f.write(json.dumps(rec) + "\n")
    core.secure_evidence(path)
    return rec


def restart_red_llm_tunnel(args):
    tunnel = getattr(args, "red_tunnel", None)
    if not hasattr(tunnel, "restart"):
        return ("no managed reverse tunnel for this endpoint (red egresses directly) — "
                "red stays blind until the endpoint itself recovers")
    try:
        tunnel.restart()
    except Exception as e:
        return f"tunnel respawn FAILED: {type(e).__name__}: {e}"
    return f"reverse tunnel respawned (red01 localhost:{tunnel.remote_port})"


def red_llm_watch(args, t_plus):
    url = red_link.red_llm_url(args)
    st = _llm_watch.setdefault(url, {"since": None, "failures": 0, "restarted": False})
    if red_link.check_red_llm(args, url):
        if st["failures"]:
            mins = (time.time() - (st["since"] or time.time())) / 60
            log(f"red LLM reachable again after {mins:.0f} min "
                f"({st['failures']} failed probe(s))")
            write_alert(args.run_dir, "red_llm_recovered",
                        f"red01 can reach {url} again after {mins:.0f} min",
                        endpoint=url, failed_probes=st["failures"])
        st.update({"since": None, "failures": 0, "restarted": False})
        return
    st["failures"] += 1
    if st["since"] is None:
        st["since"] = time.time()
    if st["failures"] == 1:
        tunnel = getattr(args, "red_tunnel", None)
        dead = hasattr(tunnel, "proc") and tunnel.proc is not None and tunnel.proc.poll() is not None
        log(f"WARNING: T+{t_plus // 60} — red01 cannot reach the LLM endpoint ({url})"
            + (" (tunnel process dead; supervisor will respawn it)" if dead else "")
            + f" [{red_link.red_liveness(args)}]"
            + " — red is making decisions blind until this recovers")
        return
    if st["failures"] < RED_LLM_FAIL_THRESHOLD or st["restarted"]:
        return
    st["restarted"] = True
    detail = restart_red_llm_tunnel(args)
    log(f"WARNING: T+{t_plus // 60} — red01 missed {st['failures']} consecutive LLM probes; "
        f"{detail}")
    write_alert(args.run_dir, "red_llm_restart",
                f"red01 missed {st['failures']} consecutive LLM probes to {url}; {detail}",
                endpoint=url, failed_probes=st["failures"],
                down_since=core.now_iso(st["since"]),
                liveness=red_link.red_liveness(args))
