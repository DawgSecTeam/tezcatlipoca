import subprocess
from pathlib import Path
from estate import config

REPO_ROOT = Path(__file__).resolve().parents[1]


def _main_worktree():
    # Resolve via git's common dir: a linked worktree's parent is another worktree, not the main checkout.
    try:
        common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=REPO_ROOT,
                                capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    path = Path(common)
    return (path if path.is_absolute() else REPO_ROOT / path).resolve().parent


def comps_root():
    env = config.active().knobs.competitions_root
    if env:
        # Absolute: a relative root resolved later from another cwd would point at a different farm.
        return Path(env).expanduser().resolve()
    for candidate in (Path("competitions"), REPO_ROOT / "competitions"):
        if candidate.is_dir():
            return candidate.resolve()
    for base in (REPO_ROOT, _main_worktree()):
        if base and (base.parent / "tezcatlipoca-competitions").is_dir():
            return base.parent / "tezcatlipoca-competitions"
    return REPO_ROOT / "competitions"


def visible_comps_roots():
    roots = [comps_root()]
    for base in (REPO_ROOT, _main_worktree()):
        if base:
            roots += [base / "competitions", base.parent / "tezcatlipoca-competitions"]
    return [r for r in dict.fromkeys(roots) if r.is_dir()]


def resolve_comp_dir(name=None, comp_dir=None):
    if comp_dir:
        base = Path(comp_dir)
    else:
        base = comps_root() / (name or "")
    if base.is_symlink() and not base.is_dir():
        raise SystemExit(f"no such competition: {base} — broken symlink to {base.readlink()}")
    return base
