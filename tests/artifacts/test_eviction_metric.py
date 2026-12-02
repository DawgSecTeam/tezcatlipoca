"""Evictions are measured from red's own checks, not from blue's prose.

run-166a1729: blue logged five `EVICTED:` lines and the gate reported 0, because the
metric read a `health_check` summary the current loop never emits. Red's own
`artifact_dead` events are the measurement; blue's prose stays a separate count.
"""

import unittest

from scrim_report import red_side


def _dead(ts, ip, kind, check):
    return {"ts": ts, "kind": "artifact_dead", "ip": ip,
            "artifact_kind": kind, "check": check}


class EvictionsFromRedChecks(unittest.TestCase):

    def test_each_dead_artifact_is_one_eviction(self):
        m = red_side.red_metrics([
            _dead("2026-12-02T01:00:00", "192.168.152.3", "persist-scheduled_task",
                  "schtasks /Query /TN 'A'"),
            _dead("2026-12-02T01:05:00", "192.168.152.3", "persist-scheduled_task",
                  "schtasks /Query /TN 'B'"),
            _dead("2026-12-02T01:06:00", "192.168.152.4", "persist-systemd_unit",
                  "systemctl is-enabled x"),
        ], 0, {})
        self.assertEqual(m["evictions"], 3)

    def test_the_same_instance_counted_once_however_often_it_reports(self):
        row = _dead("2026-12-02T01:00:00", "192.168.152.3", "persist-scheduled_task",
                    "schtasks /Query /TN 'A'")
        m = red_side.red_metrics([row, dict(row, ts="2026-12-02T01:03:00"),
                                  dict(row, ts="2026-12-02T01:06:00")], 0, {})
        self.assertEqual(m["evictions"], 1)

    def test_legacy_health_check_events_still_count(self):
        """Older event files carry the counter; replaying one must not lose its evictions."""
        m = red_side.red_metrics([{
            "ts": "2026-12-02T01:00:00", "kind": "action", "effect": "health_check",
            "ok": True, "detail": "6 footholds alive, 2 evicted"}], 0, {})
        self.assertEqual(m["evictions"], 2)

    def test_a_quiet_event_has_none(self):
        m = red_side.red_metrics([], 0, {})
        self.assertEqual(m["evictions"], 0)


if __name__ == "__main__":
    unittest.main()
