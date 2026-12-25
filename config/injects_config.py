import json
from pathlib import Path

MAX_INJECT_BYTES = 5 * 1024 * 1024  # 5 MiB


def _bounded_read(path):
    if path.stat().st_size > MAX_INJECT_BYTES:
        raise SystemExit(f"  ERROR: {path} exceeds {MAX_INJECT_BYTES} bytes")
    return path.read_text()


def load_injects(comp_dir):
    injects_dir = comp_dir / "injects"
    if not injects_dir.is_dir():
        return []

    injects = []
    for sub in sorted(injects_dir.iterdir()):
        manifest = sub / "inject.json"
        if not sub.is_dir() or not manifest.exists():
            continue
        meta = json.loads(_bounded_read(manifest))

        description = meta.get("description", "")
        if meta.get("description_file"):
            desc_path = sub / meta["description_file"]
            if desc_path.exists():
                description = _bounded_read(desc_path)

        skip = {"inject.json", meta.get("description_file")}
        files = [str(f) for f in sorted(sub.iterdir()) if f.is_file() and f.name not in skip]

        injects.append({
            "title":       meta["title"],
            "description": description,
            "open_offset_min":  meta.get("open_offset_min", 0),
            "due_offset_min":  meta.get("due_offset_min", 60),
            "close_offset_min": meta.get("close_offset_min", 90),
            "files":       files,
        })
    return injects


def resolve_inject_times(injects):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)

    def rfc3339(minutes):
        return (now + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    for inj in injects:
        inj["open_time"] = rfc3339(inj.pop("open_offset_min", 0))
        inj["due_time"] = rfc3339(inj.pop("due_offset_min", 60))
        inj["close_time"] = rfc3339(inj.pop("close_offset_min", 90))
    return injects


def injects_fingerprint(injects):
# Call BEFORE resolve_inject_times, which pops the offsets; the fingerprint keys on titles because create_injects dedups on them, and includes offsets/attachment names.
    import hashlib

    items = []
    for inj in injects or []:
        items.append({
            "title": inj.get("title"),
            "open_offset_min": inj.get("open_offset_min", 0),
            "due_offset_min": inj.get("due_offset_min", 60),
            "close_offset_min": inj.get("close_offset_min", 90),
            "files": sorted(Path(f).name for f in (inj.get("files") or [])),
            "description": inj.get("description") or "",
        })
    blob = json.dumps(items, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]
