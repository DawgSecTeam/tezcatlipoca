import contextlib
import json
import os
import re
import time
from pathlib import Path

from common.utils import local_python  # re-exported for scrim/* — see __all__
from config.config_ops import write_text_atomic
from estate import config
__all__ = ["local_python"]
REPO = Path(__file__).resolve().parent.parent
SSH_OPTS = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
SSH_NOCHECK = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
# A cycle is a scoped visit, not a shift: too long a cap collapses the event to TIMED OUT cycles.
CYCLE_TIMEOUT = int(config.active().knobs.cycle_timeout or 600)
CYCLE_TARGET_PERIOD = 480
# 60 s: a slower sample misses every DOWN->UP restoration between polls.
MONITOR_INTERVAL = 60


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def write_evidence(path, text):
    return write_text_atomic(path, text, mode=0o600)


def secure_evidence(path):
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return path


def shutil_copy(src, dst):
    dst.write_bytes(src.read_bytes())
    return dst


def shutil_copytree(src, dst):
    """Copy a tree whole; dirs_exist_ok so re-staging into a reused run-dir does not crash."""
    import shutil
    return shutil.copytree(src, dst, dirs_exist_ok=True)


def now_iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def vm_username():
    return config.active().engine.username


def is_local_endpoint(base_url):
    from scrim import llm_endpoints          # local: core is imported BY scrim/endpoints
    return llm_endpoints.is_operator_side(base_url)


def read_comp_json(comp, name):
    return json.loads((Path(comp) / name).read_text())


def read_state(comp):
    from estate import state as estate_state
    return estate_state.load_flat(comp)


def is_windows_box(box):
    return "windows" in str(box.get("template") or "")


def engine_ip_from(comp):
    return re.search(r"http://([0-9.]+)", (Path(comp) / "credentials.txt").read_text()).group(1)


def engine_proxy(key, user, engine):
    return f"ssh -i {key} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -W %h:%p {user}@{engine}"


def box_ssh_base(creds, connect_timeout=None):
    base = ["ssh", "-i", creds["KEY_PATH"], *SSH_NOCHECK]
    if connect_timeout:
        base += ["-o", f"ConnectTimeout={connect_timeout}"]
    proxy = engine_proxy(creds["KEY_PATH"], creds["VM_USER"], creds["ENGINE_IP"])
    return base + ["-o", f"ProxyCommand={proxy}"]


# The checkout-key fallback is only right for a manual checkout; central runs have no key in the worktree.
def ssh_key_path():
    raw = (config.active().ssh.private_key_path or "").strip()
    if not raw:
        return str((REPO / "proxmox").resolve())
    return str(config.ssh_key_path())
