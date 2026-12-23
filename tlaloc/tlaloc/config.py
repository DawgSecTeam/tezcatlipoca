import copy
import os
import re
from pathlib import Path

import yaml

from .errors import ConfigError

ENV_PREFIX = "TLALOC_"

DEFAULTS = {
    "run": {
        "comp": "",
        "state_dir": ".state",
        "comp_dir": "",
        "kill_file": "",
        "dry_run": False,
        "decision_window_min": 4,
        "focus_rotation_min": 12,
        "jitter_pct": 15,
        "endgame_cycle_min": 1.0,
        "error_halt_after": 8,
        "host_guard": True,
        "blue_ips": [],
        "gateway_octets": [1],
    },
    "red": {
        "assume_breach": "full",
        "depth": 3,
        "duration_min": 150,       # the event clock — the ONLY clock source
        "ladder": {
            "enabled": True,
            "tiers": [
                {"name": "observe", "at_pct": 0.00, "modes": ["recon"],
                 "boxes_per_team": 0},
                {"name": "easy",    "at_pct": 0.15, "modes": ["stop"],
                 "boxes_per_team": 1},
                {"name": "medium",  "at_pct": 0.55, "modes": ["stop", "stop_mask"],
                 "boxes_per_team": 2},
                {"name": "hard",    "at_pct": 0.72,
                 "modes": ["stop", "stop_mask", "block_port"], "boxes_per_team": 2},
                {"name": "brutal",  "at_pct": 0.86,
                 "modes": ["stop", "stop_mask", "block_port", "stop_rename_config"],
                 "boxes_per_team": 4, "unrecoverable": True},
            ],
            "pause_after_restore_min": 10,
        },
        "caps": {"max_down": 0, "min_standing": 1, "grace_min": 2,
                 "impact_cap_per_team": 0},
        "opening_takedown_min": 2,
        "windows": {"endgame_teardown": 15, "burn_down": 10, "lockout": 3},
        "budget": {"extra_pressure_max": 2, "improvise_rounds": 2,
                   "improvise_commands": 6},
    },
    "clef": {
        "enabled": True,
        "base_url": "http://203.0.113.30:8080",
        "path": "/v1/systemone",
        "model": "clef-flash",
        "api_key_env": "",
        "timeout_sec": 5,
        "max_request_tokens": 16384,
        "tokens_per_char": 0.7,
        "theta": 0.60,
        "theta_by_question": {},
        "high_stakes_effects": ["takedown", "lockout", "rotate_credlist"],
    },
    "llm": {
        "enabled": False,
        "base_url": "",
        "model": "",
        "timeout_sec": 60,
        "api_key_env": "TLALOC_LLM_API_KEY",
    },
    "c2": {
        "engine": "sliver",
        "enabled": False,
        "base_url": "",
        # Sliver operator profile (mTLS certs + token); deploy writes it 0600 on red01 — the config carries the path, never the secret.
        "operator_config": "/etc/tlaloc/sliver.cfg",
        "dns_domain": "c2.sliver.range",
        "transports": {},
        "build_servers": [],
        "username": "tlaloc",
        "password_env": "TLALOC_MYTHIC_PASSWORD",
        "operation": "",
        "verify_tls": False,
        "callback_wait_sec": 240,
        "callback_max_age_sec": 120,
        "implant_spread": "draw",
        "callback_host": "",
        "callback_port": 0,
        "task_timeout_sec": 120,
    },
    "sensors": {
        "quotient_enabled": True,
        "quotient_url": "",
        "poll_timeout_sec": 10,
        "tempo_press_window_min": 1.5,
        "tempo_ease_window_min": 4,
        "ease_silence_min": 30,
        "blue_hunting_every_n_cycles": 6,
    },
    "limits": {
        "action_timeout": 90,
        "max_retries_per_service": 6,
        "unreachable_halt_after": 8,
        "command_max_len": 200,
        "cred_spray_max": 40,
        "spray_probe_timeout": 20,
        "spray_delay_sec": 0.4,
        "nmap_top_ports": 200,
        "nmap_timing": "T4",
        "scan_timeout": 180,
    },
    "naming": {
        "mode": "full",
    },
    "effects": {
        "allow_ssh_takedown": False,
        "rekill_cron": True,
        "rotate_credlist": True,
        "decoy": False,
        "mysql_udf": False,
    },
    "evasion": {
        "preload_so": "",
    },
    "procfilter": {
        "install_dir": "",
    },
}

ENV_MAP = {
    "TLALOC_STATE_DIR": "run.state_dir",
    "TLALOC_COMP": "run.comp",
    "TLALOC_KILL_FILE": "run.kill_file",
    "TLALOC_DRY_RUN": "run.dry_run",
    "TLALOC_CLEF_URL": "clef.base_url",
    "TLALOC_CLEF_DISABLED": "clef.enabled",
    "TLALOC_LLM_URL": "llm.base_url",
    "TLALOC_LLM_MODEL": "llm.model",
    "TLALOC_MYTHIC_URL": "c2.base_url",
    "TLALOC_SLIVER_URL": "c2.base_url",
    "TLALOC_SLIVER_CONFIG": "c2.operator_config",
    "TLALOC_C2_ENGINE": "c2.engine",
    "TLALOC_EVENT_MIN": "red.duration_min",
    "TLALOC_QUOTIENT_URL": "sensors.quotient_url",
}

_TRUE_FALSE = {"1": True, "true": True, "yes": True,
               "0": False, "false": False, "no": False}


def _coerce(text):
    low = text.strip().lower()
    if low in _TRUE_FALSE:
        return _TRUE_FALSE[low]
    if re.fullmatch(r"-?\d+", text.strip()):
        return int(text.strip())
    try:
        return float(text.strip())
    except ValueError:
        return text.strip()


def _deep_merge(base, over):
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _set_dotted(cfg, dotted, value):
    node = cfg
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise ConfigError(f"env override {dotted} collides with {part}")
    node[parts[-1]] = value


def load_dotenv():
    for path in (Path(__file__).resolve().parent.parent / ".env",
                 Path("/etc/tlaloc/env")):
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_config(path=None):
    load_dotenv()
    cfg = copy.deepcopy(DEFAULTS)

    if path:
        if not Path(path).exists():
            raise ConfigError(f"config file {path} does not exist (refusing to "
                              "silently run on defaults — earlier incident)")
    else:
        path = os.environ.get(ENV_PREFIX + "CONFIG") or None
        if path is None:
            repo_cfg = Path(__file__).resolve().parent.parent / "config.yaml"
            path = str(repo_cfg) if repo_cfg.exists() else None
    if path:
        with open(path, encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"config file {path} is not a mapping")
        cfg = _deep_merge(cfg, loaded)

    for env_name, dotted in ENV_MAP.items():
        if env_name in os.environ:
            _set_dotted(cfg, dotted, _coerce(os.environ[env_name]))

    if not cfg["run"]["kill_file"]:
        cfg["run"]["kill_file"] = str(Path(cfg["run"]["state_dir"]) / "KILL")

    normalize(cfg)
    validate_config(cfg)
    return cfg


def load_compfile_red(comp_dir):
    comp_dir = Path(comp_dir)
    path = comp_dir / "Compfile"
    red = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return red
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or " " not in line:
            continue
        key, value = line.split(" ", 1)
        if key == "red_yaml":
            block = comp_dir / value.strip()
            data = yaml.safe_load(block.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ConfigError(f"{block} must contain a mapping")
            red = _deep_merge(red, data)
        elif key.startswith("red."):
            _set_dotted(red, key[len("red."):], _coerce(value))
    return red


def apply_compfile(cfg, comp_dir):
    red = load_compfile_red(comp_dir)
    if red:
        cfg["red"] = _deep_merge(cfg["red"], red)
    normalize(cfg)
    validate_config(cfg)
    return cfg


def normalize(cfg):
    red = cfg.get("red") or {}
    value = red.get("assume_breach")
    if isinstance(value, bool):
        red["assume_breach"] = "full" if value else "off"
    caps = red.get("caps") or {}
    for field in ("max_down", "impact_cap_per_team", "min_standing", "grace_min"):
        if isinstance(caps.get(field), bool):
            caps[field] = int(caps[field])
    return cfg


def validate_config(cfg):
    red = cfg.get("red") or {}
    if red.get("assume_breach") not in ("full", "light", "off"):
        raise ConfigError(f"red.assume_breach must be full|light|off, "
                          f"got {red.get('assume_breach')!r}")
    duration = red.get("duration_min")
    if not isinstance(duration, (int, float)) or duration <= 0:
        raise ConfigError("red.duration_min must be a positive number of minutes")
    if not 0 <= int(red.get("depth", 3)) <= 3:
        raise ConfigError("red.depth must be 0..3")

    ladder = red.get("ladder") or {}
    tiers = ladder.get("tiers") or []
    if ladder.get("enabled", True):
        if not tiers:
            raise ConfigError("red.ladder.tiers must not be empty when enabled")
        for i, tier in enumerate(tiers):
            name = tier.get("name") or f"tier{i}"
            if "at_min" in tier:
                # Written back against THIS event's duration: unobserved, every tier would sit at pct 0 and fire at T+0.
                if "at_pct" in tier:
                    raise ConfigError(f"ladder tier {name}: use at_pct OR at_min")
                converted = dict(tier)
                converted["at_pct"] = converted.pop("at_min") / float(duration)
                tiers[i] = converted
                tier = converted
            pct = tier.get("at_pct")
            if not isinstance(pct, (int, float)) or not 0.0 <= pct <= 1.0:
                raise ConfigError(f"ladder tier {name}: at_pct must be 0..1")
            if not isinstance(tier.get("boxes_per_team", 0), int):
                raise ConfigError(f"ladder tier {name}: boxes_per_team must be int")
        if tiers and not tiers == sorted(
                tiers, key=lambda t: t.get("at_pct", t.get("at_min", 0) / duration)):
            raise ConfigError("ladder tiers must be sorted by at_pct")

    caps = red.get("caps") or {}
    if caps.get("min_standing", 1) < 1:
        raise ConfigError("red.caps.min_standing must be >= 1 "
                          "(a team must always have one service the pin can reach)")
    for field in ("max_down", "impact_cap_per_team"):
        value = caps.get(field, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"red.caps.{field} must be an integer >= 0 "
                              f"(0 = explicitly no limit)")

    clef = cfg.get("clef") or {}
    if not 0.0 < float(clef.get("theta", 0.6)) <= 1.0:
        raise ConfigError("clef.theta must be in (0, 1]")
    if clef.get("max_request_tokens", 512) < 128:
        raise ConfigError("clef.max_request_tokens below 128 cannot carry a bundle")

    engine = str((cfg.get("c2") or {}).get("engine") or "sliver").lower()
    if engine not in ("sliver", "mythic"):
        raise ConfigError(f"c2.engine must be sliver|mythic, got {engine!r}")
    return cfg
