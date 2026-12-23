import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))


class ReapBeforeDrain(unittest.TestCase):

    def test_the_managed_server_is_reaped_before_pipes_are_drained(self):
        src = (_REPO / "scrim" / "blue_agent.py").read_text()
        reap = src.index('_reap_managed_servers(child_env.get("HOME", ""), wd)')
        drain = src.index("out, err = proc.communicate()", reap - 1)
        self.assertLess(reap, drain, "the reap must precede the drain")


class MatcherCoverage(unittest.TestCase):

    def test_the_matcher_also_uses_the_cycle_workdir(self):
        src = (_REPO / "scrim" / "blue_agent.py").read_text()
        self.assertIn("def _reap_managed_servers(home, wd=None):", src)
        self.assertIn('str(cwd).startswith(str(wd))', src)
