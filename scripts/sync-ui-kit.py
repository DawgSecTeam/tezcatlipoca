#!/usr/bin/env python3
"""Sync or drift-check portal/frontend/src/ui-kit against tezcatlipoca-dashboard/web/src/ui-kit."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_DIR = REPO_ROOT / "portal" / "frontend" / "src" / "ui-kit"
MANIFEST_NAME = "ui-kit.manifest.json"
DEFAULT_SOURCE = Path(
    os.environ.get("TEZ_DASHBOARD_ROOT", str(REPO_ROOT.parent / "tezcatlipoca-dashboard"))
) / "web" / "src" / "ui-kit"


def _kit_files(directory: Path) -> dict[str, bytes]:
    if not directory.is_dir():
        return {}
    files: dict[str, bytes] = {}
    for p in sorted(directory.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(directory).as_posix()
        if rel == MANIFEST_NAME or ".test." in p.name:
            continue
        files[rel] = p.read_bytes()
    return files


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check(source: Path | None) -> list[str]:
    errors: list[str] = []
    manifest_path = TARGET_DIR / MANIFEST_NAME
    if not manifest_path.exists():
        return [f"missing manifest: {manifest_path}"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recorded = manifest.get("files", {})
    actual = _kit_files(TARGET_DIR)

    for rel, expected_hash in sorted(recorded.items()):
        if rel not in actual:
            errors.append(f"missing vendored file: {rel}")
        elif _sha256(actual[rel]) != expected_hash:
            errors.append(
                f"vendored file modified directly ({rel}); edit tezcatlipoca-dashboard/web/src/ui-kit and run scripts/sync-ui-kit.py"
            )
    for rel in sorted(set(actual) - set(recorded)):
        errors.append(f"untracked file in vendored ui-kit: {rel}")

    if source is not None and source.is_dir():
        upstream = _kit_files(source)
        for rel in sorted(set(upstream) | set(actual)):
            if rel not in actual:
                errors.append(f"missing upstream ui-kit file in portal: {rel}")
            elif rel not in upstream:
                errors.append(f"stale file in portal ui-kit not in dashboard: {rel}")
            elif actual[rel] != upstream[rel]:
                errors.append(f"drift between dashboard and portal ui-kit: {rel}")
    return errors


def sync(source: Path) -> None:
    if not source.is_dir():
        raise SystemExit(f"ui-kit source directory not found: {source}")
    upstream = _kit_files(source)
    if not upstream:
        raise SystemExit(f"no ui-kit files found in: {source}")
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    for rel in list(_kit_files(TARGET_DIR)):
        if rel not in upstream:
            (TARGET_DIR / rel).unlink()
    manifest_files: dict[str, str] = {}
    for rel, data in sorted(upstream.items()):
        dest = TARGET_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        manifest_files[rel] = _sha256(data)
    manifest = {
        "source": "tezcatlipoca-dashboard/web/src/ui-kit",
        "files": manifest_files,
    }
    (TARGET_DIR / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Synced {len(manifest_files)} ui-kit files -> {TARGET_DIR.relative_to(REPO_ROOT)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Path to dashboard web/src/ui-kit")
    parser.add_argument("--check", action="store_true", help="Verify manifest and upstream parity without writing")
    args = parser.parse_args()
    if args.check:
        errors = check(args.source if args.source.is_dir() else None)
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print("ui-kit check passed")
        return 0
    sync(args.source)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
