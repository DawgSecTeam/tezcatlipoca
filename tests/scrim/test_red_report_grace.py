"""The red report wait must outlast one cycle after the event window.

tlaloc writes its report when its own clock ends, at the next cycle boundary: a 600 s cap
means the report can appear ten minutes after the window. A fixed 90 s wait recorded a
present red as absent (live: run-166a1729's RED-TEAM.md stub).
"""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from scrim import red_link


class ReportGrace(unittest.TestCase):

    def test_the_wait_covers_one_cycle_past_the_window(self):
        self.assertEqual(red_link.report_grace(SimpleNamespace(cycle_timeout=600)), 720)

    def test_a_short_cap_keeps_the_floor(self):
        self.assertEqual(red_link.report_grace(SimpleNamespace(cycle_timeout=10)), 130)
        self.assertEqual(red_link.report_grace(SimpleNamespace(), cap=10), 130)

    def test_the_cap_defaults_to_the_module_constant(self):
        self.assertEqual(red_link.report_grace(SimpleNamespace()),
                         red_link.core.CYCLE_TIMEOUT + 120)

    def test_an_explicit_grace_still_wins(self):
        with mock.patch.object(red_link, "_red_report_names", lambda a: []), \
                mock.patch.object(red_link.time, "sleep", lambda s: None), \
                mock.patch.object(red_link.time, "time", return_value=0):
            self.assertFalse(red_link.await_red_report(
                SimpleNamespace(cycle_timeout=600), grace=0))

    def test_a_report_that_appears_is_success(self):
        with mock.patch.object(red_link, "_red_report_names", lambda a: ["report.md"]):
            self.assertTrue(red_link.await_red_report(
                SimpleNamespace(cycle_timeout=600), grace=5))


if __name__ == "__main__":
    unittest.main()
