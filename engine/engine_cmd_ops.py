import base64
import subprocess
import time

from common.ssh_ops import engine_ssh_opts


def _run_engine_cmd(ctx, cmd, step, check=True, timeout=60, capture=False, input=None):
    argv = ["ssh", "-i", ctx["ssh_key_path"], *engine_ssh_opts(ctx),
            f"{ctx['vm_username']}@{ctx['scoring_engine_ip']}", cmd]
    try:
        return subprocess.run(argv, check=check, timeout=timeout, input=input,
                              capture_output=capture, text=capture and input is None)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"engine step {step!r} failed: {e}") from e


def push_engine_secret(ctx, path, content, *, step, timeout=30):
    """Write a secret file on the engine over STDIN: the payload must never enter the ssh argv (any same-uid process can read /proc/<pid>/cmdline)."""
    _run_engine_cmd(
        ctx,
        f"sudo mkdir -p $(dirname {path}) && "
        f"base64 -d | sudo tee {path} > /dev/null && sudo chmod 600 {path}",
        timeout=timeout, step=step, input=base64.b64encode(content.encode()))


_BUILD_ATTEMPTS = 8
_BUILD_RETRY_DELAYS = (20, 30, 45, 60, 90, 120, 120)


def _retry_over_flaky_uplink(ctx, cmd, *, step, timeout, first_flags="", attempts=None):
    attempts = attempts or _BUILD_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            return _run_engine_cmd(ctx, cmd + (first_flags if attempt == 1 else ""),
                                   timeout=timeout, step=step)
        except RuntimeError:
            if attempt == attempts:
                raise
            delay = _BUILD_RETRY_DELAYS[min(attempt - 1, len(_BUILD_RETRY_DELAYS) - 1)]
            print(f"  {step} failed (attempt {attempt}/{attempts}) — the uplink is flaky; "
                  f"retrying in {delay}s")
            time.sleep(delay)


def start_quotient(ctx, *, attempts=3, timeout=600):
    last = None
    _retry_over_flaky_uplink(ctx,
                             "cd /opt/quotient && sudo docker compose pull --ignore-buildable",
                             step="compose pull", timeout=1800)
    for attempt in range(attempts):
        try:
            _run_engine_cmd(ctx, "cd /opt/quotient && sudo docker compose up -d",
                            timeout=timeout, step="compose up")
            return
        except Exception as e:                              # noqa: BLE001 - the DB health window is a race
            last = e
            print(f"    compose up attempt {attempt + 1} failed ({e}); retrying")
            time.sleep(15)
    raise last
