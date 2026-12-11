"""Range-level flocks: one scrim per resolved competition workspace, and per range identity."""

import fcntl
import json
import os
import re
import time
from pathlib import Path


_LOCKS = {}  # lock path -> open fh (kept referenced so the flock survives)


def _locks_dir():
    return Path.home() / ".tezcatlipoca" / "locks"


def scrim_lock_path(comp):
    """The lock file for a resolved competition workspace."""
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", str(Path(comp).resolve()))
    return _locks_dir() / f"scrim-{slug}.lock"


def range_lock_path(comp):
    """The lock shared by every workspace holding the same deployed range, or None.

    The path lock alone let two copies of one range (same run id, same engine) scrim
    concurrently: each copy resolves to a different file, so both "held" one range.
    """
    from estate import state as estate_state
    flat = estate_state.load_flat(comp) or {}
    comp_name, run_id = flat.get("comp_name"), flat.get("run_id")
    if not comp_name or not run_id:
        return None                # not deployed yet: nothing but the path to serialize on
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", f"{comp_name}-{run_id}")
    return _locks_dir() / f"scrim-range-{slug}.lock"


def lock_holder(comp):
    """Return the holder metadata for this workspace's scrim lock, or None when free."""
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


def _take(lock_path, comp, range_wide):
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
        where = ("another scrim of this RANGE (holding a copy of the same deployed range)"
                 if range_wide else "another scrim of this range")
        raise SystemExit(
            f"  ERROR: {where} is already running — {lock_path.name}"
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
    return fh


def acquire_scrim_lock(comp):
    """Take this range's workspace flock and the range-identity flock, or refuse naming the holder."""
    lock_path = scrim_lock_path(comp)
    if str(lock_path) in _LOCKS:
        return
    _LOCKS[str(lock_path)] = _take(lock_path, comp, range_wide=False)
    identity_path = range_lock_path(comp)
    if identity_path is not None and str(identity_path) not in _LOCKS:
        _LOCKS[str(identity_path)] = _take(identity_path, comp, range_wide=True)


def _same_event(stamp, run_t0):
    """True when the state's recorded T0 is this run dir's T0 — the same event resuming."""
    if not stamp or run_t0 is None:
        return False
    from datetime import datetime, timezone
    try:
        recorded = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return False
    return abs(recorded.replace(tzinfo=timezone.utc).timestamp() - float(run_t0)) <= 300


def refuse_live_event(comp, allow=False, run_t0=None):
    """Refuse a scrim against a range whose state records a live (or ended) event.

    A scrim stops red, re-anchors the inject windows at its own T0 and destroys the range at
    its deadline, so pointing it at a running event destroys that event. An armed-but-paused
    range (a --hold-start deploy) is the scrim's own starting point; a --resume-event whose
    run-dir T0 is the state's T0 is the same event continuing. --allow-live-range overrides.
    """
    from estate import state as estate_state
    flat = estate_state.load_flat(comp) or {}
    if allow or not flat:
        return
    ended = bool(flat.get("ended"))
    live = bool(flat.get("started") or flat.get("engine_unpaused")) and not ended
    if not ended and not live:
        return
    if live and _same_event(flat.get("t0"), run_t0):
        return
    raise SystemExit(
        f"  ERROR: {Path(comp)} records a {'ended' if ended else 'live'} event "
        f"(started={bool(flat.get('started'))}, "
        f"engine_unpaused={bool(flat.get('engine_unpaused'))}, ended={ended}) — a scrim "
        f"would stop red, move the inject windows and destroy this range at its deadline "
        f"(F-075). Scrim a fresh range, or pass --allow-live-range to do it deliberately."
    )


def acquire_range_engine_lock(comp):
    """Take the range's engine flock so a no-deploy scrim serializes with deploys/redeploys.

    Never called on the full-deploy path: its create-competition child takes the same lock,
    and a parent holding it would refuse the child it is about to spawn.
    """
    from nakonops.nakon_lock_ops import acquire_engine_lock
    from common.constants import SCORING_ENGINE_VMID
    from estate import state as estate_state
    flat = estate_state.load_flat(comp) or {}
    vmid = int(flat.get("scoring_vm_id") or SCORING_ENGINE_VMID)
    platform = flat.get("platform") or "proxmox"
    if platform != "proxmox":
        acquire_engine_lock(vmid, scope=f"{platform}-{flat.get('run_id') or Path(comp).name}")
    else:
        acquire_engine_lock(vmid)
