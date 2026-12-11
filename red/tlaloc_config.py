"""tlaloc configuration parsing, validation, and rendering."""

import json
import os
import subprocess
from pathlib import Path

from common.utils import competition_name, local_python

REPO = Path(__file__).resolve().parents[1]
TLALOC_REPO = REPO / "tlaloc"

RED_USER = "sysadmin"
INSTALL_DIR = "/opt/tlaloc"
CONFIG_PATH = "/etc/tlaloc/config.yaml"
STATE_DIR = "/var/lib/tlaloc"
INTEL_DIR = "/var/lib/tlaloc/intel"
UNIT = "tlaloc.service"
UNIT_SRC = TLALOC_REPO / "systemd" / "tlaloc.service"
# red01 hosts Mythic; the C2 images overran a beacon-sized disk and Docker never started.
DEFAULT_RED_DISK_GB = 60

CONFIG_KEYS = ("assume_breach", "depth", "duration_min", "ladder", "caps",
               "opening_takedown_min", "windows", "budget")
TAKEDOWN_MODES = ("stop", "stop_mask", "stop_rename", "stop_break_config",
                  "stop_rename_config", "block_port", "recon")


def compfile_lines(comp_dir):
    out = {}
    try:
        text = (Path(comp_dir) / "Compfile").read_text()
    except FileNotFoundError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or " " not in line:
            continue
        key, value = line.split(" ", 1)
        out[key] = value.strip()
    return out


def _coerce(text):
    text = text.strip()
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            continue
    return text


def _set_dotted(target, dotted, value):
    node = target
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def red_block(comp_dir):
    block = {}
    lines = compfile_lines(comp_dir)
    if "red_yaml" in lines:
        import yaml
        path = Path(comp_dir) / lines["red_yaml"]
        if path.exists():
            loaded = yaml.safe_load(path.read_text()) or {}
            if isinstance(loaded, dict):
                block.update(loaded)
    for key, value in lines.items():
        if key.startswith("red."):
            _set_dotted(block, key[len("red."):], _coerce(value))
    over = os.environ.get("TEZ_TLALOC_DURATION_MIN")
    if over:
        try:
            block["duration_min"] = float(over)
        except ValueError:
            raise RuntimeError(f"TEZ_TLALOC_DURATION_MIN must be minutes, got {over!r}")
    return block


def red_disk_gb(comp_dir, default=None):
    raw = compfile_value(comp_dir, "red.disk_gb")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else int(default or DEFAULT_RED_DISK_GB)


def compfile_value(comp_dir, key):
    return compfile_lines(comp_dir).get(key, "")


def validate_red_block(block):
    problems = []
    mode = block.get("assume_breach", "full")
    if mode not in ("full", "light", "off"):
        problems.append({"field": "red.assume_breach",
                         "problem": f"must be full|light|off, got {mode!r}"})
    depth = block.get("depth", 3)
    if not isinstance(depth, int) or not 0 <= depth <= 3:
        problems.append({"field": "red.depth", "problem": "must be 0..3"})
    duration = block.get("duration_min")
    if duration is not None and (not isinstance(duration, (int, float)) or duration <= 0):
        problems.append({"field": "red.duration_min",
                         "problem": "must be a positive number of minutes"})
    tiers = ((block.get("ladder") or {}).get("tiers")) or []
    dur_val = float(duration) if isinstance(duration, (int, float)) and duration > 0 else 150.0
    last = -1.0
    for tier in tiers:
        name = tier.get("name", "?")
        pct = tier.get("at_pct")
        at_min = tier.get("at_min")
        if pct is None and at_min is None:
            problems.append({"field": f"red.ladder.tiers[{name}]",
                             "problem": "needs at_pct or at_min"})
            continue
        if pct is not None:
            if not 0.0 <= float(pct) <= 1.0:
                problems.append({"field": f"red.ladder.tiers[{name}]",
                                 "problem": "at_pct must be 0..1"})
            elif float(pct) < last:
                problems.append({"field": f"red.ladder.tiers[{name}]",
                                 "problem": "tiers must be sorted by time"})
            else:
                last = float(pct)
        elif at_min is not None:
            if float(at_min) < 0:
                problems.append({"field": f"red.ladder.tiers[{name}]",
                                 "problem": "at_min must be >= 0"})
            elif (float(at_min) / dur_val) < last:
                problems.append({"field": f"red.ladder.tiers[{name}]",
                                 "problem": "tiers must be sorted by time"})
            else:
                last = float(at_min) / dur_val
        unknown = [m for m in (tier.get("modes") or []) if m not in TAKEDOWN_MODES]
        if unknown:
            problems.append({"field": f"red.ladder.tiers[{name}]",
                             "problem": f"unknown mechanism(s) {unknown}"})
    caps = block.get("caps") or {}
    if caps and int(caps.get("min_standing", 1)) < 1:
        problems.append({"field": "red.caps.min_standing",
                         "problem": "must be >= 1 (the pin needs one reachable service)"})
    # 0 means NO limit. An omitted cap silently ships an uncapped red (F-043), so the
    # comp must state both; only an explicit 0 is an opt-in to unlimited.
    if mode != "off":
        for field in ("max_down", "impact_cap_per_team"):
            value = caps.get(field)
            if value is None:
                problems.append({"field": f"red.caps.{field}",
                                 "problem": "must be set explicitly — 0 opts into NO "
                                            "limit; an omitted cap is refused"})
            elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
                problems.append({"field": f"red.caps.{field}",
                                 "problem": "must be an integer >= 0 (0 = no limit)"})
    engine = str(block.get("c2_engine") or "sliver").strip().lower()
    if engine not in ("sliver", "mythic"):
        problems.append({"field": "red.c2_engine",
                         "problem": f"must be sliver|mythic, got {engine!r}"})
    spread = str(block.get("c2_implant_spread") or "draw").strip().lower()
    if spread not in ("draw", "full"):
        problems.append({"field": "red.c2_implant_spread",
                         "problem": f"must be draw|full, got {spread!r}"})
    return problems


def tlaloc_config(comp_dir, block=None, *, comp_id=None, engine_ip=None,
                  red_ip=None, quotient_url=None, clef_url=None, c2_url=None,
                  c2_operation=None, c2=None, c2_engine=None, llm=None):
    """The body of /etc/tlaloc/config.yaml — a diff against tlaloc's DEFAULTS."""
    block = block if block is not None else red_block(comp_dir)
    comp_dir = Path(comp_dir).resolve()
    from estate import state as estate_state
    platform = (estate_state.read_flat(comp_dir) or {}).get("platform") or "proxmox"
    cfg = {
        "run": {"comp": comp_id or competition_name(comp_dir),
                "comp_dir": INTEL_DIR,
                "state_dir": STATE_DIR,
                "kill_file": f"{STATE_DIR}/KILL",
                "dry_run": False,
                "host_guard": True,
                **({"gateway_octets": [1, 2]} if platform == "gcp" else {})},
        "red": {k: v for k, v in block.items() if k in CONFIG_KEYS},
    }
    if "assume_breach" not in cfg["red"]:
        cfg["red"]["assume_breach"] = "full"
    if "depth" not in cfg["red"]:
        cfg["red"]["depth"] = 3
    if engine_ip or quotient_url:
        cfg["sensors"] = {"quotient_enabled": True,
                          "quotient_url": quotient_url or f"http://{engine_ip}"}
    if clef_url:
        cfg.setdefault("clef", {}).update({
            "base_url": clef_url,
            "api_key_env": "TLALOC_LLM_API_KEY",
            "model": str(block.get("clef_model") or "clef-flash"),
            "timeout_sec": 15})
    if c2_url:
        cfg.setdefault("c2", {}).update({"enabled": True, "base_url": c2_url,
                                         "operation": c2_operation or cfg["run"]["comp"]})
    if c2:
        cfg.setdefault("c2", {}).update(c2)
    if c2_engine:
        cfg.setdefault("c2", {})["engine"] = c2_engine
    spread = str(block.get("c2_implant_spread") or "").strip()
    if spread:
        cfg.setdefault("c2", {})["implant_spread"] = spread
    if llm:
        cfg["llm"] = dict(llm)
    return cfg


def write_config(comp_dir, path=None, **kwargs):
    import yaml
    target = Path(path) if path else Path(comp_dir) / ".tlaloc-config.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(tlaloc_config(comp_dir, **kwargs),
                                     sort_keys=False))
    target.chmod(0o600)
    return target


def contract_fields(runner=None):
    runner = runner or _default_runner
    proc = runner([local_python(), "-m", "tlaloc", "verify-config",
                   "--print-contract"], cwd=str(TLALOC_REPO), capture_output=True,
                  text=True, timeout=60)
    if getattr(proc, "returncode", 1) != 0:
        return []
    try:
        return json.loads(getattr(proc, "stdout", "") or "[]")
    except ValueError:
        return []


def _default_runner(cmd, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(cmd, **kwargs)
