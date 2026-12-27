import contextlib
import copy
import fcntl
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from common.fs import write_text_atomic

SCHEMA_VERSION = 2
STATE_NAME = "estate-state.json"
LOCK_NAME = ".estate-state.lock"

_LOCKS_GUARD = threading.Lock()
_DIR_LOCKS: dict[Path, threading.RLock] = {}
_HELD = threading.local()  # comp_dir -> flock depth held by this thread (a bare flock is per fd)
_MISSING = object()


def _dir_lock(comp_dir: Path) -> threading.RLock:
    key = comp_dir.resolve()
    with _LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DIR_LOCKS[key] = lock
        return lock


def _holds() -> dict:
    held = getattr(_HELD, "dirs", None)
    if held is None:
        held = _HELD.dirs = {}
    return held


@contextlib.contextmanager
def _state_lock(comp_dir: Path):
    comp_dir = Path(comp_dir)
    key = comp_dir.resolve()
    with _dir_lock(comp_dir):
        held = _holds()
        if held.get(key):
            # Re-entrant: a second flock on another fd would block on the lock this thread holds.
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return
        try:
            comp_dir.mkdir(parents=True, exist_ok=True)
            fh = open(comp_dir / LOCK_NAME, "a+")
        except OSError as e:
            # Fail closed: writing unlocked let every writer race silently.
            raise SystemExit(
                f"  ERROR: cannot open the estate state lock {comp_dir / LOCK_NAME} ({e}) — "
                f"refusing to write {STATE_NAME} without serializing it against the other "
                f"writers. Fix the lock path's permissions and retry.")
        with fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            held[key] = 1
            try:
                yield
            finally:
                del held[key]
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def update(comp_dir, mutator):
    comp_dir = Path(comp_dir)
    with _state_lock(comp_dir):
        doc = EstateState.load(comp_dir)
        result = mutator(doc)
        doc.save()
        return result

_LIST_SECTIONS = {"resources"}
# `red` has two writers (red01_ops' identity, tlaloc_ops' run summary) and is read through the flat view by teardown and the scrim harness: merged, never replaced.
_MERGED_FLAT = ("red",)
# Derived identity: never deleted by an absorb that omits it.
_NEVER_DELETE = {"comp_name"}

_FLAT_SECTION = {
    "comp_name": "identity", "run_id": "identity", "scoring_vm_id": "identity",
    "engine_mgmt_ip": "identity", "engine_mgmt_gw": "identity", "endpoint": "identity",
    "node": "identity", "datastore": "identity", "name": "identity",
    "platform": "identity",
    "teams": "secrets", "admin_password": "secrets", "scoring_password": "secrets",
    "postgres_password": "secrets", "redis_password": "secrets", "box_password": "secrets",
    "box_creds": "secrets", "domain_creds": "secrets", "inject_password": "secrets",
    "portal_student_secret": "secrets",
    "engine_build_info": "templates", "engine_template_vmid": "templates",
    "engine_template_hash": "templates", "golden_template_ids": "templates",
    "golden_ids_by_slot": "templates", "golden_hashes": "templates",
    "boxes": "roster",
}
_FLAT_SECTIONS = ("identity", "secrets", "templates", "roster")


def state_path(comp_dir):
    return Path(comp_dir) / STATE_NAME


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _resource_identity(entry):
    return (entry["kind"], entry.get("vmid") if entry.get("vmid") is not None
            else (entry.get("bridge") or entry.get("name")))


def _resource_key(entry):
    # Node-scoped: the same bridge name exists on more than one host in a multi-node range.
    return (_resource_identity(entry), entry.get("node") or "")


def _skeleton(comp_dir):
    from common.utils import competition_name
    return {
        "schema_version": SCHEMA_VERSION,
        "identity": {"comp_name": competition_name(comp_dir)},
        "secrets": {},
        "roster": {},
        "placement": None,
        "red": {},
        "templates": {},
        "resources": [],
        "run": {},
        "teardown": {},
        "updated_at": "",
    }


def _merge(base, disk, mine):
    if base == mine:
        return disk
    if base == disk:
        return mine
    if isinstance(base, dict) and isinstance(disk, dict) and isinstance(mine, dict):
        merged = dict(disk)
        for key in set(base) | set(mine):
            value = _merge(base.get(key, _MISSING), disk.get(key, _MISSING),
                           mine.get(key, _MISSING))
            if value is _MISSING:
                merged.pop(key, None)
            else:
                merged[key] = value
        return merged
    return mine


@dataclass
class EstateState:
    comp_dir: Path
    data: dict
    # As loaded: save() diffs against it so a load->mutate->save writer cannot clobber a section another writer committed while this snapshot was open.
    base: dict = field(default_factory=dict, repr=False)

    @classmethod
    def load(cls, comp_dir):
        comp_dir = Path(comp_dir)
        path = state_path(comp_dir)
        if not path.exists():
            data = _skeleton(comp_dir)
        else:
            try:
                data = json.loads(path.read_text())
            except ValueError:
                raise SystemExit(f"  ERROR: {path} is corrupt — refusing to start from a "
                                 f"reset state (it holds this competition's secrets and VM "
                                 f"ownership; repair or move it aside by hand)")
            version = data.get("schema_version") or 0
            if version != SCHEMA_VERSION:
                raise SystemExit(f"  ERROR: {path} is schema v{version}; this code "
                                 f"understands v{SCHEMA_VERSION}. "
                                 f"{'Upgrade tezcatlipoca' if version > SCHEMA_VERSION else 'Redeploy'}, "
                                 f"or remove the range with the version that wrote it.")
        return cls(comp_dir, data, copy.deepcopy(data))

    def save(self):
        self.data["updated_at"] = _now()
        path = state_path(self.comp_dir)
        with _state_lock(self.comp_dir):
            # Re-read under the lock and merge so a concurrent commit is not dropped; a document absent on disk was deleted, not rewritten.
            merged = (_merge(self.base, EstateState.load(self.comp_dir).data, self.data)
                      if path.exists() else self.data)
            if merged is not self.data:
                self.data.clear()
                self.data.update(merged)
            write_text_atomic(path, json.dumps(self.data, indent=2), mode=0o600)
            self.base = copy.deepcopy(self.data)

    def section(self, name):
        return self.data.setdefault(name, [] if name in _LIST_SECTIONS else {})

    def record(self, kind, node, name, vmid=None, bridge=None, tags=None):
        entry = {"kind": kind, "node": node, "name": name, "vmid": vmid, "bridge": bridge,
                 "tags": sorted(tags or []), "at": _now()}
        key = _resource_key(entry)
        entries = self.section("resources")
        for existing in entries:
            if _resource_key(existing) == key:
                existing.update(entry)
                return
        entries.append(entry)

    def forget(self, kind, name=None, vmid=None, bridge=None, node=None):
        wanted = _resource_identity({"kind": kind, "vmid": vmid, "bridge": bridge,
                                     "name": name})
        entries = self.section("resources")

        def matches(entry):
            return (_resource_identity(entry) == wanted
                    and (node is None or (entry.get("node") or "") == node))

        kept = [e for e in entries if not matches(e)]
        removed = len(entries) - len(kept)
        entries[:] = kept
        return removed

    def resources(self, kind=None, node=None):
        return [e for e in self.section("resources")
                if (kind is None or e["kind"] == kind)
                and (node is None or e["node"] == node)]

    def checkpoint(self, phase):
        self.section("run")["last_phase"] = phase
        self.save()

    def absorb(self, flat, replace=True):
        flat = dict(flat)
        for section in _FLAT_SECTIONS:
            target = self.section(section)
            for key, owner in _FLAT_SECTION.items():
                if owner != section:
                    continue
                if key in flat:
                    target[key] = flat.pop(key)
                elif replace and key not in _NEVER_DELETE:
                    target.pop(key, None)
        for key in _MERGED_FLAT:
            if key in flat:
                self.section(key).update(flat.pop(key))
        run = self.section("run")
        if replace:
            run.clear()
        run.update(flat)

    def flatten(self):
        flat = {}
        for key, section in _FLAT_SECTION.items():
            container = self.data.get(section) or {}
            if key in container:
                flat[key] = container[key]
        for key in _MERGED_FLAT:
            value = self.data.get(key) or {}
            if value:
                flat[key] = dict(value)
        flat.update(self.data.get("run") or {})
        # Multi-node records the engine address per placement, not in identity — without this fallback, verify and every resume read a state document with no scoring engine.
        placement = self.data.get("placement") or {}
        for key in ("engine_mgmt_ip", "engine_mgmt_gw"):
            if not flat.get(key) and placement.get(key):
                flat[key] = placement[key]
        return flat


def clear_teardown_journal(comp_dir):
    """Clear teardown progress: a redeploy reuses the run id, so stale "done" entries would skip this range's evidence collection and red verdict."""
    if not state_path(comp_dir).exists():
        return
    def _clear(document):
        if document.data.get("teardown"):
            document.data["teardown"] = {}
    update(comp_dir, _clear)


def load_all(comps_root):
    return [EstateState.load(path.parent)
            for path in sorted(Path(comps_root).glob(f"*/{STATE_NAME}"))]


def read_flat(comp_dir):
    comp_dir = Path(comp_dir)
    if not state_path(comp_dir).exists():
        return None
    return EstateState.load(comp_dir).flatten()


def load_flat(comp_dir):
    return read_flat(comp_dir) or {}


def team_vmids(comp_dir):
    return sorted(row["vmid"] for row in EstateState.load(comp_dir).resources("team_box")
                  if row["vmid"])


def write_flat(comp_dir, flat):
    update(comp_dir, lambda document: document.absorb(flat))
