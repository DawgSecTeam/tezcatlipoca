import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Ctx:
    cfg: dict                    # frozen config (never mutated mid-run)
    world: Any
    log: Any
    intel: Any
    gate: Any
    ssh: Any
    c2: Any = None
    c2_builders: Any = None
    sensors: Any = None
    policy: Any = None
    decider: Any = None
    payload_manifest: Any = None
    dry_run: bool = False        # THE dry-run flag — single source
    comp: str = ""
    rng: random.Random = field(default_factory=random.Random)
    now: Callable[[], float] = time.time

    def os_of(self, ip):
        rec = self.world.target_record(ip) or {}
        if rec.get("os"):
            return rec["os"]
        team_box = self.intel.box_by_ip(ip)
        if team_box:
            return "windows" if team_box.get("windows") else "linux"
        fh = self.world.foothold(ip)
        if fh:
            return "windows" if fh.get("windows") else "linux"
        return "linux"

    def is_windows(self, ip):
        return self.os_of(ip) == "windows"
