"""The window/coverage/reaction arithmetic behind the 2026-12 gate fixes.

Pinned here (each shape comes from an archived set that was mis-scored):
  * an 8-minute window cannot afford two 600 s cycles -> the cadence gates are n/a and one
    `window_affordable` gate says why (run-08401dde-run5/run-7?);
  * a scoreboard series that starts at T+139 hides the first kill and restore ->
    `snapshot_coverage` FAILs instead of scoring "parallel monologues" (run-14f621e3);
  * a set with no event phase is a FAILED RUN that is not scored (run-c0f795c7);
  * a takedown within 15 min of a restore is a restore-reaction even when it hits a
    different service (run-d9fcfb56), and the same-service-only count stays available.
"""

import json
import tempfile
import unittest
from pathlib import Path

from scrim_report import blue_side, gate_table, render


def _run(tmp, *, duration=90, teams=1, t0=1000.0, snaps=None, final=None):
    run_dir = Path(tmp) / "run-gate"
    (run_dir / "evidence" / "red").mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({
        "competition": "c", "teams": teams, "duration_min": duration, "t0": t0,
        "phases": ([{"phase": "verify", "at": "2026-12-01T00:00:00"},
                    {"phase": "event", "at": "2026-12-01T00:05:00", "t0": t0}]
                   if t0 is not None else [{"phase": "verify", "at": "2026-12-01T00:00:00"}]),
    }))
    (run_dir / "evidence" / "red" / "events.jsonl").write_text("\n".join(json.dumps(e) for e in
        [{"ts": "2026-12-01T00:05:03Z", "kind": "action", "ok": True, "tactic": "takedown",
          "target": "192.168.101.4", "detail": "x", "service": "web01-http"}]))
    series = snaps if snaps is not None else [(5, {"team1": {"web01-http": False}}),
                                             (60, {"team1": {"web01-http": True}})]
    lines = []
    for tp, states in series:
        lines.append(json.dumps({
            "t_plus_sec": tp,
            "teams": {t: [{"service": s, "up": up} for s, up in svcs.items()]
                      for t, svcs in states.items()}}))
    (run_dir / "scoreboard-state.jsonl").write_text("\n".join(lines))
    (run_dir / "evidence" / "final-scoreboard.json").write_text(json.dumps(
        final or {"teams": [], "injects": [], "services": {"team1": [{"service": "web01-http", "up": True}]}}))
    return run_dir


class Calibration(unittest.TestCase):

    def test_an_eight_minute_window_cannot_afford_two_cycles(self):
        cal = gate_table.calibrate(8, 600, teams=2)
        self.assertFalse(cal["affordable"])
        self.assertEqual(cal["cycles"], 0)
        self.assertIn("8 min", cal["note"])

    def test_two_hours_affords_six_cycles_per_shared_lane(self):
        self.assertEqual(gate_table.calibrate(120, 600, teams=2)["cycles"], 6)

    def test_an_unrecorded_window_is_unknown_not_zero(self):
        cal = gate_table.calibrate(0, 600)
        self.assertIsNone(cal["affordable"])
        self.assertIsNone(cal["cycles"])


class WindowGate(unittest.TestCase):

    def test_a_short_window_marks_cadence_n_a_and_fails_the_arithmetic(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, meta = render.build_report(_run(tmp, duration=8, teams=2))
        self.assertIn("window_affordable", text)
        self.assertIn("window too short", text)
        self.assertEqual(meta["verdict"], "NOT READY")
        rows = [l for l in text.splitlines() if l.startswith("|")]
        # `injects` is n/a for a different reason here (the fixture publishes none), so the
        # window wording is asserted only for gates that would otherwise be graded.
        for key in ("cycles_rc0", "restorations", "notebook_entries"):
            row = next(r for r in rows if f"| blue | {key} " in r)
            self.assertIn("n/a (window affords", row, key)


class CoverageGate(unittest.TestCase):

    def test_a_series_starting_after_t0_does_not_score_restorations(self):
        late = [(139, {"team1": {"web01-http": False}}),
                (200, {"team1": {"web01-http": True}})]
        with tempfile.TemporaryDirectory() as tmp:
            text, meta = render.build_report(_run(tmp, snaps=late))
        self.assertTrue(meta["coverage"]["gap"])
        self.assertIn("snapshot_coverage", text)
        self.assertIn("coverage gap", text)

    def test_a_series_from_t0_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, meta = render.build_report(_run(tmp))
        self.assertFalse(meta["coverage"]["gap"])


class NoEvent(unittest.TestCase):

    def test_a_set_with_no_event_phase_is_failed_and_unscored(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, meta = render.build_report(_run(tmp, t0=None))
        self.assertEqual(meta["verdict"], "FAILED RUN")
        self.assertTrue(meta["no_event"])
        self.assertIsNone(meta["score"])
        self.assertIn("no event", text)


class RestoreReactions(unittest.TestCase):

    def test_a_takedown_after_a_restore_counts_even_on_another_service(self):
        down = {"team1": {"windows": [(0, 600, "db01-sql")], "restorations": 1,
                          "ttrs_min": [10], "down_min": 10, "max_simultaneous_down": 1}}
        timeline = [(590, "team1 web01", "web01-http", "takedown"),   # before the restore
                    (610, "team1 dc01", "dc01-ldap", "takedown")]     # 10 s after it
        self.assertEqual(blue_side.reactions_after_restores(down, timeline), 1)

    def test_a_takedown_long_after_the_restore_is_not_a_reaction(self):
        down = {"team1": {"windows": [(0, 600, "x")], "restorations": 1, "ttrs_min": [10],
                          "down_min": 10, "max_simultaneous_down": 1}}
        timeline = [(600 + 3600, "h", "y", "takedown")]
        self.assertEqual(blue_side.reactions_after_restores(down, timeline), 0)

    def test_one_takedown_cannot_answer_two_restores(self):
        down = {"team1": {"windows": [(0, 600, "x"), (700, 800, "y")], "restorations": 2,
                          "ttrs_min": [10, 1.7], "down_min": 11.7, "max_simultaneous_down": 1}}
        timeline = [(700, "h", "z", "takedown")]
        self.assertEqual(blue_side.reactions_after_restores(down, timeline), 1)


class VerdictFile(unittest.TestCase):

    def test_the_cli_writes_the_machine_verdict_beside_the_markdown(self):
        from scrim_report import cli
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = _run(tmp)
            argv = __import__("sys").argv
            __import__("sys").argv = ["scrim-report.py", str(run_dir)]
            try:
                cli.main()
            finally:
                __import__("sys").argv = argv
            verdict = json.loads((run_dir / "verdict.json").read_text())
            self.assertEqual(verdict["status"], "NOT READY")
            self.assertIn("calibration", verdict)
            self.assertIn("gates", verdict)
