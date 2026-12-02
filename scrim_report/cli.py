"""Interaction report for an agent-scrim run dir — writes INTERACTION.md next to FINDINGS.md."""

import argparse
import json
import sys
from pathlib import Path

from scrim_report import render


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing INTERACTION.md")
    args = ap.parse_args()
    run_dir = Path(args.run_dir)
    if not run_dir.is_dir():
        sys.exit(f"no such run dir: {run_dir}")
    report, summary = render.build_report(run_dir)
    if args.stdout:
        print(report)
    else:
        out = run_dir / "INTERACTION.md"
        out.write_text(report)
        # The machine verdict beside it: the dashboard records this on the run record, and
        # nothing downstream should parse markdown to learn whether a rehearsal passed.
        verdict = {
            "schema": 1,
            "status": summary.get("verdict"),
            "score": summary.get("score"),
            "gates": summary.get("gates"),
            "calibration": summary.get("calibration"),
            "coverage": summary.get("coverage"),
            "unattributed_down": summary.get("unattributed_down"),
            "no_event": summary.get("no_event", False),
            "generated_at": summary.get("generated_at"),
        }
        (run_dir / "verdict.json").write_text(json.dumps(verdict, indent=1))
        print(f"wrote {out} and verdict.json")
    score_str = "n/a" if summary.get("score") is None else str(summary["score"])
    print(f"interaction score: {score_str} "
          f"({summary['gates_failed']} gate(s) failed)")
