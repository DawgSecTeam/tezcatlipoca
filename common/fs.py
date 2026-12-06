"""Atomic filesystem writes for state and secret files."""

import contextlib
import os
from pathlib import Path


def write_text_atomic(path, text, mode=0o600):
    """Write text atomically via a sibling temp file with mode applied at creation."""
    path = Path(path)
    tmp_path = path.with_name(path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    os.replace(tmp_path, path)
