import hashlib
import os
from pathlib import Path


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_facts(path):
    path = Path(path)
    return {"bytes": path.stat().st_size, "sha256": sha256_file(path)}


def seal_local_file(src, dest):
    # 0600-at-creation rather than chmod-after: these files quote credentials and flags
    src, dest = Path(src), Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dest.resolve():
        # a scrim run's evidence/engine IS the collector's target (src == dest): unlinking the destination first would delete src and fail the copy — silently losing final-scoreboard.json
        os.chmod(dest, 0o600)
        facts = file_facts(dest)
        facts["source"] = str(src)
        return facts
    write_bytes_atomic(dest, src.read_bytes())
    facts = file_facts(dest)
    facts["source"] = str(src)
    return facts


def write_bytes_atomic(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    return path
