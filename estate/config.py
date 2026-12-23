import os
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = str(REPO_ROOT / "tezcatlipoca.toml")
CONFIG_ENV = "TEZ_CONFIG"

_SPEC = {
    "proxmox.endpoint": "",
    "proxmox.api_token": "",
    "proxmox.node": "pve",
    "proxmox.datastore": "local-lvm",
    "proxmox.template_vm_id": 0,
    "proxmox.mgmt_bridge": "vmbr0",
    "proxmox.tls_fingerprint": "",
    "proxmox.ca_bundle": "",
    "gcp.credentials_path": ".gcp-sa.json",
    "gcp.zone": "",
    "gcp.ingress_sources": "",
    "gcp.max_engine_nics": 4,
    "gcp.windows_service_account": "",
    # OAuth scopes for the guest SA: the default is the narrowest useful; cloud-platform is the maximum and must be an explicit opt-in.
    "gcp.windows_service_account_scopes":
        "https://www.googleapis.com/auth/logging.write",
    # template name -> {"image": "<name>", "project": "<image project>"} (stock or custom)
    "gcp.image_map": {},
    "ssh.public_key": "",
    "ssh.private_key_path": "",
    "engine.username": "sysadmin",
    "engine.mgmt_ip": "",
    "engine.mgmt_gw": "",
    "engine.mgmt_ip_band": "",
    "headscale.url": "",
    "headscale.ssh_host": "",
    "headscale.ssh_user": "",
    "headscale.ssh_password": "",
    # The VPS host key ("ssh-ed25519 AAAA...") pinned from an out-of-band read; without it the control-plane channel is an unauthenticated first contact on the public internet.
    "headscale.ssh_host_key": "",
    "headscale.infra_user": "cyberrange-infra",
    "headscale.key_ttl": "72h",
    "portal.open": False,
    "knobs.box_dns": "1.1.1.1 8.8.8.8",
    "knobs.thin_headroom": 1.0,
    "knobs.cycle_timeout": 600,
    "knobs.python": "",
    "knobs.competitions_root": "",
    "knobs.gaia_path": "",
    # Kit sources with in-tree defaults (an estate may host its own fork); TEZ_BLUE_KIT_REPO / TEZ_C3RBERUS_REPO override the clone URLs (Compfile c3rberus_repo still outranks).
    "knobs.blue_kit_repo": "",
    "knobs.c3rberus_repo": "",
    # The decision model red asks (clef): a competition pins red.clef_url; this is the estate-wide default, exported as TEZ_CLEF_URL.
    "knobs.clef_url": "",
    # The decision model's name; a competition pins red.clef_model; estate-wide default, exported as TEZ_CLEF_MODEL.
    "knobs.clef_model": "",
    # Operator override for tlaloc's event clock (minutes): a range kept up past its scheduled length goes quiet once red.duration_min has elapsed. Set this instead of editing what a competition gets graded on.
    "knobs.tlaloc_duration_min": 0.0,
    "knobs.team_identifiers": "",
    "knobs.scoring_vmid": 0,
    "knobs.artifacts_archive": "",
    "knobs.scrim_web01_port": 0,
    "knobs.qga_bridge": "vmbr0",
    "knobs.qga_pkg_branch": "",
    "knobs.qga_stage_dir": "/tmp/pfsense-qga-pkgs",
    "knobs.pfsense_qga_vmid": 0,
    "knobs.pfsense_provision_vmid": 0,
    "knobs.vyos_vmid": 0,
    "knobs.vyos_iso_url": "",
    "knobs.vyos_iso_storage": "local",
    "knobs.vyos_storage": "",
    "knobs.vyos_bridge": "vmbr0",
    "knobs.vyos_pw": "",
    "knobs.build_mode": "node",
    "knobs.build_operator_iface": "",
    "knobs.build_bootstrap_ip": "",
    "knobs.box_cloud_init_timeout": 600,
    # A competition supplies the in-path firewall seed; only the supported factory export is installed unless this explicit operator knob allows a trusted custom one.
    "knobs.allow_custom_firewall_seed": False,
}

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class ConfigError(SystemExit, RuntimeError):
    """A mandatory config key is missing: dual-derived so a tolerant path can catch it while a top-level caller still exits with a one-line message."""


def env_name(key):
    return "TEZ_" + key.removeprefix("knobs.").upper().replace(".", "_")


def ssh_key_path():
    raw = Path(active().ssh.private_key_path)
    if raw.is_absolute():
        return raw
    return (REPO_ROOT / raw).resolve()


def _refuse(key, expected, raw):
    raise ConfigError(
        f"  ERROR: config '{key}' must be {expected}, got {raw!r} — fix it in the profile "
        f"or {env_name(key)}.")


def _coerce(key, default, raw, source):
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        if source != "file" and isinstance(raw, str):
            text = raw.strip().lower()
            if text in _TRUE:
                return True
            if text in _FALSE:
                return False
        _refuse(key, "a boolean (true/false)", raw)
    if isinstance(default, dict):
        # A table (gcp.image_map) reads from the toml alone; env strings cannot carry it.
        if isinstance(raw, dict):
            return dict(raw)
        _refuse(key, "a table", raw)
    if isinstance(default, int):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        if source != "file" and isinstance(raw, str) and raw.isdigit():
            return int(raw)
        _refuse(key, "a number (an integer, no fractional part)", raw)
    if isinstance(default, float):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        if source != "file" and isinstance(raw, str):
            try:
                return float(raw)
            except ValueError:
                pass
        _refuse(key, "a number", raw)
    if not isinstance(raw, str):
        _refuse(key, "a string", raw)
    return raw


def _dig(document, key):
    node = document
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _read_toml(path):
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"  ERROR: {path} is not valid TOML: {e}")


class _Section:
    __slots__ = ("_config", "_prefix")

    def __init__(self, config, prefix):
        self._config = config
        self._prefix = prefix

    def __getattr__(self, name):
        key = f"{self._prefix}.{name}"
        if key not in _SPEC:
            raise AttributeError(f"no config key '{key}'")
        return self._config.get(key)


def _validate_file_keys(document, path):
    unknown = []

    def _walk(node, prefix):
        if not isinstance(node, dict):
            return
        for k, v in node.items():
            dotted = f"{prefix}.{k}" if prefix else k
            if dotted in _SPEC:
                if isinstance(_SPEC[dotted], dict):
                    continue
                if isinstance(v, dict):
                    unknown.append(dotted)
            elif isinstance(v, dict) and any(s.startswith(dotted + ".") for s in _SPEC):
                _walk(v, dotted)
            else:
                unknown.append(dotted)

    _walk(document, "")
    if unknown:
        raise ConfigError(
            f"  ERROR: unknown config key(s) in {path}: {', '.join(sorted(unknown))} — "
            f"check tezcatlipoca.toml for typos.")


class Config:
    def __init__(self, path=None):
        raw = path or os.environ.get(CONFIG_ENV) or DEFAULT_PATH
        resolved = Path(raw).expanduser()
        # Anchored at the repo root: the profile must not change identity with the cwd.
        self.path = resolved if resolved.is_absolute() else REPO_ROOT / resolved
        self._file = _read_toml(self.path)
        _validate_file_keys(self._file, self.path)
        self._resolved = {}
        for key, default in _SPEC.items():
            value = _dig(self._file, key)
            self._resolved[key] = default if value is None else _coerce(key, default, value, "file")
        # The environment is snapshotted here, once: an override exported after startup must not change a value this Config resolved.
        self._env = {}
        for key in _SPEC:
            value = os.environ.get(env_name(key))
            if value is not None:
                # An explicitly empty env var is a value, not an absence: `TEZ_ENGINE_MGMT_IP=""` means DHCP and must not fall through to the profile's static address.
                self._env[key] = _coerce(key, _SPEC[key], value, "env")
        self._overrides = {}
        for prefix in ("proxmox", "gcp", "ssh", "engine", "headscale", "portal", "knobs"):
            setattr(self, prefix, _Section(self, prefix))

    def get(self, key):
        if key in self._overrides:
            return self._overrides[key]
        if key in self._env:
            return self._env[key]
        return self._resolved[key]

    def require(self, key):
        value = self.get(key)
        if value in ("", 0, None):
            raise ConfigError(
                f"  ERROR: config '{key}' is not set. Set it in {self.path} "
                f"(or export {env_name(key)}).")
        return value

    def is_set(self, key):
        return (key in self._overrides or key in self._env
                or _dig(self._file, key) is not None)

    def activate(self, values):
        coerced = {}
        for key, value in values.items():
            if key not in _SPEC:
                raise ConfigError(
                    f"  ERROR: cannot activate unknown config key '{key}' — it is not declared "
                    f"in estate/config.py's _SPEC.")
            coerced[key] = _coerce(key, _SPEC[key], value, "override")
        previous = {k: self._overrides.get(k) for k in coerced}
        self._overrides.update(coerced)
        return previous

    def deactivate(self, previous):
        for key, value in previous.items():
            if value is None:
                self._overrides.pop(key, None)
            else:
                self._overrides[key] = value


_ACTIVE = None


def active():
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = Config()
    return _ACTIVE


def configure(path=None):
    global _ACTIVE
    _ACTIVE = Config(path)
    return _ACTIVE


def reset():
    global _ACTIVE
    _ACTIVE = None


def require(key):
    return active().require(key)


def require_proxmox_identity():
    cfg = active()
    if cfg.get("proxmox.endpoint") or cfg.get("proxmox.api_token"):
        return
    raise ConfigError(
        f"  ERROR: config 'proxmox.endpoint' (or 'proxmox.api_token') is not set. Set the "
        f"estate identity in {cfg.path} (or export TEZ_PROXMOX_ENDPOINT / "
        f"TEZ_PROXMOX_API_TOKEN) — teardown's verify_clean needs it even when nodes.json "
        f"supplied the deploy's endpoint.")


def gcp_credentials_path():
    raw = Path(active().get("gcp.credentials_path"))
    return str(raw if raw.is_absolute() else (REPO_ROOT / raw).resolve())


def require_gcp_identity():
    cfg = active()
    missing = []
    if not cfg.get("gcp.zone"):
        missing.append("gcp.zone")
    key = Path(gcp_credentials_path())
    if not key.is_file():
        missing.append(f"the service-account key at {key} (gcp.credentials_path)")
    if missing:
        raise ConfigError(
            f"  ERROR: gcp identity incomplete: {', '.join(missing)}. Set it in {cfg.path} "
            f"(or TEZ_GCP_ZONE / TEZ_GCP_CREDENTIALS_PATH) — the gcp provider needs both "
            f"to authenticate and place the run.")
    key.stat()  # also surfaces permission errors eagerly


def proxmox_env():
    cfg = active()
    return {
        env_name("proxmox.endpoint"): cfg.proxmox.endpoint,
        env_name("proxmox.api_token"): cfg.proxmox.api_token,
        env_name("proxmox.node"): cfg.proxmox.node,
        env_name("proxmox.datastore"): cfg.proxmox.datastore,
        env_name("proxmox.template_vm_id"): str(cfg.proxmox.template_vm_id),
    }
