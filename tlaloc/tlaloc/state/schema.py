"""State primitives: timestamps, atomic writes, schema version. world.json is written 0600 (holds credentials by design), atomically and behind an flock; reload-then-mutate-then-save, deliberately NO merge."""

import calendar
import os
import tempfile
import time

# Bump ONLY with a deliberate schema change; a different-version world.json is refused (fresh state dir per comp).
SCHEMA = 2


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def parse_ts(ts):
    try:
        return calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return 0


def atomic_write(path, text, mode=0o600):
    path = __import__("pathlib").Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
