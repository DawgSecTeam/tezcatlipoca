"""Host-local flock-guarded slot ledger preventing concurrent deploys from claiming the same vmid."""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

TTL = 6 * 3600


def _path():
    explicit = os.environ.get("TEZ_SLOT_LEDGER")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".tezcatlipoca")
    return Path(base) / "slot-reservations.json"


@contextmanager
def _transaction():
    """Exclusive access to the live ledger; writes it back unless fn() raised."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            entries = {}
        now = time.time()
        entries = {r: e for r, e in entries.items() if e.get("expires", 0) > now}
        yield entries, now
        tmp = path.with_name(f"{path.name}.{os.getpid()}")
        tmp.write_text(json.dumps(entries, indent=1, sort_keys=True))
        os.replace(tmp, path)


def _owner(comp_dir):
    """Key reservations by the competition's workspace: a resume must re-claim, not collide."""
    return str(Path(comp_dir).resolve())


def _holder_alive(entry):
    """Whether the process that claimed this entry still exists.

    A killed run (a service restart, a SIGKILLed deploy) leaves its claims behind for the full
    TTL, and every later deploy of that competition was refused for hours with "another deploy
    running on this host" while nothing was running. An entry that names a dead pid is stale.
    An entry with no pid predates this check and is treated as live: staleness is only provable
    when it is recorded.
    """
    pid = entry.get("pid")
    if not pid:
        return True
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def claim(comp_dir, resources, run_id="", ttl=TTL):
    """Reserve `resources`; returns [(resource, holder)] conflicts, empty when claimed."""
    owner = _owner(comp_dir)
    with _transaction() as (entries, now):
        conflicts = [(r, entries[r]) for r in map(str, resources)
                     if r in entries and entries[r].get("owner") != owner
                     and _holder_alive(entries[r])]
        if conflicts:
            return conflicts
        for resource in map(str, resources):
            entries[resource] = {"owner": owner, "run_id": str(run_id),
                                 "pid": os.getpid(), "expires": now + ttl}
    return []


def release(comp_dir):
    """Drop every reservation this competition's workspace holds.

    Best effort: this is bookkeeping, and a teardown must never fail because the ledger is
    unwritable (a read-only home, a full disk) — the live VMs are the real collision evidence.
    """
    owner = _owner(comp_dir)
    try:
        with _transaction() as (entries, _now):
            for resource in [r for r, e in entries.items() if e.get("owner") == owner]:
                del entries[resource]
    except OSError:
        pass
