"""A Compfile quotient_ref becomes engine git command text. The deploy-boundary validator
refuses hostile refs, but the sink keeps its own defense: a ref carrying a quote, space or
shell operator must stay ONE argv word, never a separate command (defense in depth, F-016
family). Captured command; nothing is executed."""

import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from engine import engine_bootstrap_ops  # noqa: E402

HOSTILE_REFS = ["main; id", "main' ; id", "release/$(id)", "main && id"]


def _word_after(argv, flag, start=0):
    return argv[argv.index(flag, start) + 1]


class CloneRefQuoting(unittest.TestCase):
    def test_a_hostile_branch_stays_one_argv_word(self):
        for ref in HOSTILE_REFS:
            with self.subTest(ref=ref):
                cmd = engine_bootstrap_ops._clone_quotient_cmd(ref)
                argv = shlex.split(cmd)
                self.assertEqual(_word_after(argv, "--branch"), ref)
                # Neither a separator nor the "id" of a `; id` payload becomes its own word.
                self.assertNotIn(";", argv)
                self.assertNotIn("id", argv)
                self.assertNotIn(f"--branch {ref}", cmd)

    def test_a_hostile_ref_is_quoted_in_the_fetch_branch_too(self):
        # The 40-hex branch's ref is normally an exact SHA; force the branch to prove its
        # fetch word is quoted as well, so a future ref grammar cannot reopen the hole.
        ref = "main; id"
        with patch.object(engine_bootstrap_ops.re, "fullmatch", return_value=True):
            cmd = engine_bootstrap_ops._clone_quotient_cmd(ref)
        argv = shlex.split(cmd)
        # skip the earlier `git remote add origin {url}`
        self.assertEqual(_word_after(argv, "origin", argv.index("fetch")), ref)
        self.assertNotIn(";", argv)

    def test_a_40_hex_sha_is_unchanged(self):
        sha = "a" * 40
        cmd = engine_bootstrap_ops._clone_quotient_cmd(sha)
        argv = shlex.split(cmd)
        self.assertEqual(_word_after(argv, "origin", argv.index("fetch")), sha)
        self.assertIn("checkout -q FETCH_HEAD", cmd)

    def test_no_ref_clones_the_default_branch(self):
        cmd = engine_bootstrap_ops._clone_quotient_cmd("")
        self.assertNotIn("--branch", cmd)
        self.assertIn("git clone --depth 1 --recurse-submodules", cmd)


if __name__ == "__main__":
    unittest.main()
