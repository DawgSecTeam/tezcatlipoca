"""Atomic, durable filesystem writes for state and secret files."""

import contextlib
import os
from pathlib import Path


def write_text_atomic(path, text, mode=0o600):
    """Write text atomically; the successor is fsynced and keeps `mode` whatever a stale tmp held."""
    path = Path(path)
    tmp_path = path.with_name(path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    os.replace(tmp_path, path)
    # The fd above only sets a mode when it CREATES the tmp: a leftover 0644 tmp (a crash, a
    # backup restore, anything planted in the dir) would otherwise publish the target 0644.
    os.chmod(path, mode)
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
