"""A capture that cannot reach the engine must say INCOMPLETE, not score the run.

run-c5625d98-run11: another session destroyed the range mid-event; stage_capture raised
`ValueError: /api/teams is not JSON` and the run died with a traceback, leaving a
mid-event INTERACTION.md that read like a final verdict.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scrim import evidence
from scrim_report import render


def _run_dir(tmp, capture_incomplete):
    run_dir = Path(tmp) / "run-x"
    (run_dir / "evidence").mkdir(parents=True)
    (run_dir / "evidence" / "final-scoreboard.json").write_text(json.dumps({
        "captured_at": "2026-12-02T00:00:00", "teams": [], "injects": [],
        "services": {"team1": None}, "capture_incomplete": capture_incomplete}))
    return run_dir


class CaptureMarksItselfIncomplete(unittest.TestCase):

    def test_a_team_whose_tid_cannot_be_read_is_skipped_not_fatal(self):
        import scrim.evidence as ev
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-x"
            (run_dir / "evidence").mkdir(parents=True)
            args = SimpleNamespace(run_dir=str(run_dir), teams=1)
            creds = {"ENGINE_IP": "10.0.0.1"}
            with mock.patch.object(ev.scoreboard_monitor, "_cred_team_names",
                                   return_value=["team1"]), \
                    mock.patch.object(ev.quotient_api, "qget",
                                      return_value=SimpleNamespace(stdout="")), \
                    mock.patch.object(ev.quotient_api, "_team_tid",
                                      side_effect=ValueError("/api/teams is not JSON")), \
                    mock.patch.object(ev.quotient_api, "_qlogin", lambda *a, **k: None), \
                    mock.patch.object(ev.core, "write_evidence",
                                      lambda p, t: Path(p).write_text(t)), \
                    mock.patch.object(ev.core, "shutil_copy", lambda a, b: b), \
                    mock.patch.object(ev, "capture_engine_evidence", lambda ev_dir: []), \
                    mock.patch.object(ev, "capture_blue_evidence", lambda *a: None), \
                    mock.patch.object(ev.procs, "run_tree",
                                      lambda *a, **k: SimpleNamespace(
                                          returncode=0, stdout='{"ok":true}', stderr="")):
                ev.stage_capture(args, creds)          # must not raise
            dump = json.loads((run_dir / "evidence" / "final-scoreboard.json").read_text())
            self.assertIn("team1", dump["capture_incomplete"])


class VerdictSaysIncomplete(unittest.TestCase):

    def test_an_incomplete_dump_renders_incomplete_not_a_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = _run_dir(tmp, ["team1"])
            text, meta = render.build_report(run_dir)
            self.assertIn("INCOMPLETE", text)
            self.assertIn("team1", text)
            self.assertEqual(meta["incomplete"], ["team1"])
            self.assertEqual(meta["verdict"], "INCOMPLETE")
            self.assertIsNone(meta["score"])

    def test_a_complete_dump_is_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = _run_dir(tmp, [])
            text, _meta = render.build_report(run_dir)
            self.assertNotIn("INCOMPLETE", text)


if __name__ == "__main__":
    unittest.main()
