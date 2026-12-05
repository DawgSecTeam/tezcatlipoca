"""Test-process isolation for the two deliberate process-globals: `estate.config` and the `TEZ_*` environment."""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Locks live under ~/.tezcatlipoca/locks and would contend with a REAL deploy on a
# shared ops host; point home at a temp dir instead.
_HOME = tempfile.mkdtemp(prefix="tez-tests-home-")
atexit.register(shutil.rmtree, _HOME, True)
Path.home = classmethod(lambda cls: Path(_HOME))

# Strip the live estate identity before collection imports any driver.
for _key in [k for k in os.environ if k.startswith("TEZ_")]:
    del os.environ[_key]
os.environ["TEZ_TEST_OFFLINE"] = "1"


@pytest.fixture(autouse=True)
def _isolated_config():
    from estate import config
    config.reset()
    yield
    for key in [k for k in os.environ
                if k.startswith("TEZ_") and k != "TEZ_TEST_OFFLINE"]:
        del os.environ[key]
    config.reset()
