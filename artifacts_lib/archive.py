"""Durable copies of test folders (outside the repo, hash-verified)."""

import shutil
from pathlib import Path

from common.utils import record_degradation

from .hashing import sha256_file
from .paths import test_dir, valid_test_key
from estate import config


def default_archive_root():
# Durable home for test folders whose worktree is about to be deleted.
#
# Same convention as the deploy locks (~/.tezcatlipoca/): outside the repo, so discarding a
# practice-run worktree cannot take a month of test history with it.
    return Path(config.active().knobs.artifacts_archive
                or Path.home() / ".tezcatlipoca" / "automated-tests")


def archive_test(comp_dir, key, *, dest_root=None):
# Copy a finished test folder outside the repo and verify every byte landed.
#
# Only needed when the comp dir lives in a linked worktree — but there the alternative is
# losing the artifact with the worktree, so the copy is verified by hash, not assumed.
    comp_dir = Path(comp_dir)
    if not valid_test_key(key):
        raise RuntimeError(f"invalid test-folder key {key!r} (one path component, no '..')")
    source = test_dir(comp_dir, key)
    if not source.is_dir():
        raise RuntimeError(f"no such test folder: {source}")
    dest = Path(dest_root or default_archive_root()) / comp_dir.name / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Copy beside the destination and swap at the end: an interrupted re-archive must not leave
    # the previous verified copy already deleted.
    staging = dest.with_name(dest.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    try:
        shutil.copytree(source, staging)
        drift = [str(path.relative_to(source)) for path in source.rglob("*") if path.is_file()
                 and (not (staging / path.relative_to(source)).exists()
                      or sha256_file(staging / path.relative_to(source)) != sha256_file(path))]
        if drift:
            raise RuntimeError(
                f"archive verification failed for {len(drift)} file(s): {drift[:5]}")
        if dest.exists():
            shutil.rmtree(dest)
        staging.replace(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    record_degradation("artifacts-archived", f"{source} -> {dest}")
    return dest
