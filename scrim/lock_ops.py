"""Range-level flock: one scrim per resolved competition workspace."""

import fcntl
import json
import os
import re
import time
from pathlib import Path


_LOCKS = {}  # lock path -> open fh (kept referenced so the flock survives)


def scrim_lock_path(comp):
    """The lock file for a resolved competition workspace."""
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", str(Path(comp).resolve()))
    return Path.home() / ".tezcatlipoca" / "locks" / f"scrim-{slug}.lock"


def lock_holder(comp):
    """Who holds this workspace's scrim lock, or None when it is free.

    The lock is the range's only in-flight marker that outlives a process table: a
    manually-run scrim holds it, and the dashboard's run store does not know about that
    one. Teardown tests it before touching anything (live: another session's destroy
    erased a range whose scrim was 20 minutes into its event, run-f44496fd).
    """
    lock_path = scrim_lock_path(comp)
    if not lock_path.exists():
        return None
    try:
        fh = open(lock_path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        text = (fh.read() or "").strip()
        fh.close()
        try:
            return json.loads(text) if text else {"pid": "?"}
        except ValueError:
            return {"pid": text or "?"}
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()
    return None


def acquire_scrim_lock(comp):
    """Take this range's scrim flock, or refuse naming the holder; idempotent per process.

    Two scrims of one range collide on everything the harness touches: the fire test (each
    stops nginx, so the second reads the first's DOWN), red01 (a second red deploy
    reconfigures the first's live red), and the Quotient sessions (a qlogin may evict the
    other harness's cookie; the 2026-10-18 probe did not reproduce it, but the lock also
    guards the shared fire-test target — seen with two concurrent scrims on one range, one
    of them cancelled). The flock releases on process exit
    or crash, exactly like `nakonops.nakon_lock_ops.acquire_engine_lock`.
    """
    lock_path = scrim_lock_path(comp)
    if str(lock_path) in _LOCKS:
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # a+ never truncates on open, so a refusal can still read the holder's line
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        holder = (fh.read() or "").strip()
        fh.close()
        try:
            info = json.loads(holder) if holder else {}
        except ValueError:
            info = {"pid": holder}          # a pre-JSON lock file still names its holder
        raise SystemExit(
            f"  ERROR: another scrim of this range is already running — {lock_path.name}"
            + (f" (pid {info.get('pid')}, since {info.get('started') or '?'})"
               if info else "")
            + ". Two scrims of one range collide on the fire test, on red01, and on the "
              "Quotient team sessions. Wait for it (find it with "
              "pgrep -f run-agent-scrim.py), or scrim a different range."
        )
    fh.seek(0)
    fh.truncate()
    # JSON so a refusal can name the holder precisely (teardown reads this to refuse).
    fh.write(json.dumps({"pid": os.getpid(), "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                         "comp": str(Path(comp).resolve())}))
    fh.flush()
    _LOCKS[str(lock_path)] = fh
