import importlib
import os
from typing import Protocol, runtime_checkable

PROXMOX = "proxmox"
GCP = "gcp"
KNOWN = (PROXMOX, GCP)


@runtime_checkable
class Provider(Protocol):

    PLATFORM: str

    def gateway_octet(self) -> int: ...
    def box_ip(self, identifier: int, last_octet: int) -> str: ...
    def engine_nic_name(self, index: int) -> str: ...
    def exec_linux(self, node: str, vmid: int, cmd: str, timeout: int = 120): ...
    def exec_windows(self, node: str, vmid: int, script: str, timeout: int = 120): ...
    def recreate_box(self, ctx, target): ...
    def standing_owned(self, comp_name: str, run_id: str, full: bool = True) -> list[str]: ...
    def pause_estate(self, document): ...


def resolve(platform):
    if platform not in KNOWN:
        raise SystemExit(f"  ERROR: unknown provider {platform!r} — known: {', '.join(KNOWN)}")
    module = importlib.import_module(f"providers.{platform}.pipeline")
    if module.PLATFORM != platform:
        raise SystemExit(f"  ERROR: providers.{platform}.pipeline declares PLATFORM={module.PLATFORM!r}")
    return module


def platform_from_env(override=None, previous_state=None):
    if override:
        return override
    env = os.environ.get("TEZ_PLATFORM", "").strip()
    if env:
        return env
    recorded = (previous_state or {}).get("platform") or ""
    if recorded in KNOWN:
        return recorded
    return PROXMOX


def platform_of_ctx(ctx):
    platform = getattr(ctx, "platform", "") or ""
    if platform in KNOWN:
        return platform
    recorded = (getattr(ctx, "previous_state", None) or {}).get("platform") or ""
    if recorded in KNOWN:
        return recorded
    return PROXMOX


def of_ctx(ctx):
    return resolve(platform_of_ctx(ctx))


def platform_from_state(comp_dir):
    from estate import state
    flat = state.load_flat(comp_dir)
    recorded = flat.get("platform") if flat else ""
    return recorded if recorded in KNOWN else PROXMOX


def endpoint_label(platform):
    if platform == GCP:
        from estate import config
        from providers.gcp.client import load_credentials
        project = load_credentials(config.gcp_credentials_path())["project_id"]
        zone = config.active().gcp.zone
        # the state write normalizes a trailing slash away — the derived label must be byte-identical to the recorded one or every gcp teardown self-refuses
        return f"gcp://{project}/{zone}" if zone else f"gcp://{project}"
    return ""


def require_identity(platform):
    from estate import config
    if platform == GCP:
        config.require_gcp_identity()
    else:
        config.require_proxmox_identity()
