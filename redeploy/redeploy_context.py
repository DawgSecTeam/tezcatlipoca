from dataclasses import dataclass
from typing import Any


@dataclass
class RedeployContext:
    comp_dir: Any
    name: str
    comp_name: str
    node: str
    teams: Any
    boxes: Any
    difficulty: Any
    state: dict
    state_path: Any
    ctx: dict
