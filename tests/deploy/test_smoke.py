import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

from common.comp_paths import comps_root

_REPO = Path(__file__).resolve().parents[2]
_FATAL = ("undefined name", "may be undefined", "syntax error", "invalid syntax",
          "unable to detect undefined names", "redefinition of unused")


class SmokeGate(unittest.TestCase):
    def test_pyflakes_no_undefined_names(self):
        if importlib.util.find_spec("pyflakes") is None:
            self.skipTest("pyflakes not installed")
        files = sorted(str(p) for p in _REPO.glob("*.py"))
        out = subprocess.run([sys.executable, "-m", "pyflakes", *files],
                             capture_output=True, text=True, cwd=_REPO)
        bad = [l for l in (out.stdout + out.stderr).splitlines()
               if any(k in l.lower() for k in _FATAL)]
        self.assertEqual(bad, [], "pyflakes found fatal issues:\n" + "\n".join(bad))

    def test_plan_only_temp_comp_needs_no_sibling_repo(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "planc"
            comp.mkdir()
            (comp / "Compfile").write_text("name planc\nscenario t\ndifficulty 1\n")
            (comp / "boxes.json").write_text(json.dumps([
                {"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 2, "last_octet": 2,
                 "memory_mb": 2048, "disk_gb": 20}]))
            env = {**os.environ, "TEZ_COMPETITIONS_ROOT": tmp,
                   "TEZ_PROXMOX_ENDPOINT": "https://pve.invalid:8006",
                   "TEZ_PROXMOX_API_TOKEN": "x"}
            out = subprocess.run(
                [sys.executable, "create-competition.py", "--comp-dir", str(comp),
                 "--plan-only"],
                capture_output=True, text=True, cwd=_REPO, timeout=60, env=env)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("PLAN for 'planc'", out.stdout)



if __name__ == "__main__":
    unittest.main()
