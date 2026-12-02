#!/usr/bin/env python3
"""Run the scrim harness from a prepared worktree.

A manual run needs four things the dashboard does implicitly — the worktree, `.env`, the
estate SSH key and the vendored nakon tree — and each missing one aborted a run in the
2026-11-23 flash-next session (fire test read a dead box; `FileNotFoundError: vendor/nakon`;
a scrim.env whose KEY_PATH vanished with another worktree). This builds all four, prints
what it used, then execs `run-agent-scrim.py` with the arguments you passed.

    tools/scrim-run.py --ref fix/scrim-core-2h --competition scrim-one-light \\
        --comp-dir /data/runs/run-x/comp --teams 2 --duration-min 30 --skip-deploy --keep-range

Range runs still belong to the dashboard; this is the recovery/manual path.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _env(name):
    return (os.environ.get(name) or "").strip() or None


def _env_file_value(path, key):
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip() or None
    except OSError:
        return None
    return None


def resolve(argv):
    """Where everything comes from. Raises SystemExit naming the missing input."""
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--engine-repo", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--ssh-key", default=None)
    ap.add_argument("--worktree", default=None)
    known, rest = ap.parse_known_args(argv)

    data = Path(known.data_dir or _env("TEZ_DASHBOARD_DATA") or "~").expanduser()
    checkout = Path(known.engine_repo or _env("TEZ_ENGINE_REPO")
                    or (data / "engine" if (data / "engine").exists() else REPO)).expanduser()
    if not (checkout / "run-agent-scrim.py").exists():
        raise SystemExit(f"--engine-repo {checkout} is not an engine checkout "
                         f"(no run-agent-scrim.py)")
    env_file = Path(known.env_file or _env("TEZ_ENGINE_ENV_FILE") or "").expanduser()
    if not str(env_file) or not env_file.is_file():
        raise SystemExit("no engine env file: pass --env-file or set TEZ_ENGINE_ENV_FILE "
                         "(the driver would start with no endpoint, node or token)")
    # The estate key location is the dashboard's TEZ_ENGINE_PROXMOX_FILE (what the runner
    # copies into every worktree); the engine's own TEZ_SSH_PRIVATE_KEY_PATH is relative to
    # the checkout, so resolve it there.
    key_raw = (known.ssh_key or _env("TEZ_ENGINE_PROXMOX_FILE")
               or _env_file_value(env_file, "TEZ_SSH_PRIVATE_KEY_PATH") or "proxmox")
    key = Path(key_raw).expanduser()
    if not key.is_absolute():
        key = (checkout / key).resolve()
    if not key.is_file():
        raise SystemExit(f"no estate SSH key at {key}: pass --ssh-key, set "
                         f"TEZ_ENGINE_PROXMOX_FILE (or TEZ_SSH_PRIVATE_KEY_PATH in "
                         f"{env_file}), or place proxmox in {checkout}")
    nakon = Path(_env("TEZ_NAKON_PATH") or (checkout / "vendor" / "nakon")).expanduser()
    if not (nakon / "nakon").is_dir():
        raise SystemExit(f"no vendored nakon at {nakon}: set TEZ_NAKON_PATH to a nakon "
                         f"checkout (vendor/nakon/nakon must exist)")
    if known.worktree:
        worktree = Path(known.worktree).expanduser()
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        worktree = data / "runs" / f"manual-{stamp}" / "engine"
    return {"ref": known.ref, "checkout": checkout, "env_file": env_file, "key": key,
            "nakon": nakon, "worktree": worktree, "args": rest}


def _rev(checkout, ref):
    """The commit a ref names, trying it as given and then as origin/<ref>."""
    for candidate in (ref, f"origin/{ref}"):
        r = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify",
                            f"{candidate}^{{commit}}"], capture_output=True, text=True)
        if r.returncode == 0:
            return (r.stdout or "").strip().splitlines()[0]
    return None


def prepare(plan):
    """Cut the worktree and install the four prerequisites."""
    wt = plan["worktree"]
    wt.parent.mkdir(parents=True, exist_ok=True)
    fetch = subprocess.run(["git", "-C", str(plan["checkout"]), "fetch", "origin",
                            "--quiet"], capture_output=True, text=True)
    if fetch.returncode != 0:
        raise SystemExit(f"git fetch failed: {(fetch.stderr or '').strip()[-300:]}")
    sha = _rev(plan["checkout"], plan["ref"])
    if sha is None:
        raise SystemExit(f"no such ref {plan['ref']!r} in {plan['checkout']} (tried it and "
                         f"origin/{plan['ref']})")
    print(f"  commit   : {sha}")
    add = subprocess.run(["git", "-C", str(plan["checkout"]), "worktree", "add",
                          "--detach", str(wt), sha],
                         capture_output=True, text=True)
    if add.returncode != 0:
        raise SystemExit(f"worktree add failed: {(add.stderr or '').strip()[-300:]}")
    shutil.copyfile(plan["env_file"], wt / ".env")
    (wt / ".env").chmod(0o600)
    shutil.copyfile(plan["key"], wt / "proxmox")
    (wt / "proxmox").chmod(0o600)
    (wt / "vendor").mkdir(exist_ok=True)
    slot = wt / "vendor" / "nakon"
    if slot.is_symlink() or slot.exists():
        slot.unlink()
    slot.symlink_to(plan["nakon"])
    return wt


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    plan = resolve(argv)
    print(f"  ref      : {plan['ref']}")
    print(f"  checkout : {plan['checkout']}")
    print(f"  worktree : {plan['worktree']}")
    print(f"  env      : {plan['env_file']}")
    print(f"  key      : {plan['key']}")
    print(f"  nakon    : {plan['nakon']}", flush=True)
    wt = prepare(plan)
    driver = [sys.executable, "-u", str(wt / "run-agent-scrim.py")] + plan["args"]
    os.chdir(wt)
    os.execv(driver[0], driver)


if __name__ == "__main__":
    main()
