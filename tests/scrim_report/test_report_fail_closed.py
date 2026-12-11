"""F-076 — a scrim report must not grade missing/self-authored evidence as validated.

* a missing final capture is INCOMPLETE (it used to silently drop the injects gate to n/a);
* restoration/inject/notebook numbers are labelled self-reported, never "validated";
* stage_capture always leaves a final-scoreboard dump, even when it dies mid-capture.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from scrim import evidence  # noqa: E402
from scrim_report import render  # noqa: E402


def _run_dir(tmp, *, event=True, final=True):
    run_dir = Path(tmp) / "run-f076"
    (run_dir / "evidence").mkdir(parents=True)
    phases = ([{"phase": "verify", "at": "2026-12-01T00:00:00"},
               {"phase": "event", "at": "2026-12-01T00:05:00", "t0": 1000.0}]
              if event else [{"phase": "verify", "at": "2026-12-01T00:00:00"}])
    (run_dir / "run.json").write_text(json.dumps(
        {"competition": "c", "teams": 1, "duration_min": 90,
         "t0": 1000.0 if event else None, "phases": phases}))
    (run_dir / "scoreboard-state.jsonl").write_text(json.dumps(
        {"t_plus_sec": 5, "teams": {"team1": [{"service": "web01-http", "up": False}]}}))
    if final:
        (run_dir / "evidence" / "final-scoreboard.json").write_text(json.dumps(
            {"teams": [], "injects": [],
             "services": {"team1": [{"service": "web01-http", "up": True}]},
             "capture_incomplete": []}))
    return run_dir


class MissingCaptureIsIncomplete(unittest.TestCase):

    def test_an_event_without_a_final_capture_is_incomplete_not_graded(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, meta = render.build_report(_run_dir(tmp, final=False))
        self.assertEqual(meta["verdict"], "INCOMPLETE")
        self.assertIsNone(meta["score"])
        self.assertTrue(meta["incomplete"])
        self.assertIn("INCOMPLETE", text)

    def test_a_complete_capture_is_not_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            _text, meta = render.build_report(_run_dir(tmp))
        self.assertNotEqual(meta["verdict"], "INCOMPLETE")

    def test_a_run_that_never_reached_an_event_stays_a_failed_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            _text, meta = render.build_report(_run_dir(tmp, event=False, final=False))
        self.assertEqual(meta["verdict"], "FAILED RUN")
        self.assertTrue(meta["no_event"])


class SelfReportedLabels(unittest.TestCase):

    def test_restorations_and_blue_numbers_are_labelled_self_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, _meta = render.build_report(_run_dir(tmp))
        self.assertIn("SELF-REPORTED", text)
        self.assertIn("self-reported", text)
        # the old claim of a scoreboard-confirmed blue restore is gone from the evidence text
        self.assertNotIn("scoreboard-confirmed", text)


class CaptureAlwaysWritesTheDump(unittest.TestCase):

    def test_a_capture_that_dies_still_leaves_an_incomplete_dump(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-dies"
            (run_dir / "evidence").mkdir(parents=True)
            args = SimpleNamespace(run_dir=str(run_dir), teams=1)
            with mock.patch.object(evidence.scoreboard_monitor, "_cred_team_names",
                                   side_effect=RuntimeError("engine unreachable")), \
                    mock.patch.object(evidence, "log", lambda *a, **k: None):
                with self.assertRaises(RuntimeError):
                    evidence.stage_capture(args, {"ENGINE_IP": "10.0.0.1"})
            dump = json.loads((run_dir / "evidence" / "final-scoreboard.json").read_text())
        self.assertIn("capture_stage", dump["capture_incomplete"])


if __name__ == "__main__":
    unittest.main()
