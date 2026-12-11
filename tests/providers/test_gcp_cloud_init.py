"""The GCP cloud-config user-data is a serialized document, not interpolated YAML.

The packet's box_password is authored data: a newline in it must stay inside its scalar
instead of composing keys cloud-init would execute as root at first boot.
"""

import sys
import unittest
from pathlib import Path

import yaml

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from providers.gcp.image_ops import cloud_config_user  # noqa: E402


def _parse(document):
# user-data is plain metadata text: the header line is cloud-init's marker, then YAML.
    header, body = document.split("\n", 1)
    assert header == "#cloud-config", header
    return yaml.safe_load(body)


class CloudConfigUser(unittest.TestCase):
    def test_benign_password_round_trips(self):
        parsed = _parse(cloud_config_user("blueteam", "n0t_sus1", "ssh-ed25519 AAA test"))
        self.assertEqual(list(parsed), ["users", "ssh_pwauth"])
        user = parsed["users"][0]
        self.assertEqual(user, {
            "name": "blueteam",
            "plain_text_passwd": "n0t_sus1",
            "lock_passwd": False,
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "shell": "/bin/bash",
            "ssh_authorized_keys": ["ssh-ed25519 AAA test"],
        })
        self.assertIs(parsed["ssh_pwauth"], True)

    def test_newline_password_is_one_scalar_not_structure(self):
        password = "n0t_sus1\nruncmd:\n  - [touch, /tmp/pwned]"
        parsed = _parse(cloud_config_user("blueteam", password, "ssh-ed25519 AAA test"))
        # The composed keys never materialize: the document still has exactly the
        # cloud-config sections the function means to emit.
        self.assertEqual(sorted(parsed), ["ssh_pwauth", "users"])
        self.assertIs(parsed["ssh_pwauth"], True)
        self.assertEqual(len(parsed["users"]), 1)
        self.assertEqual(parsed["users"][0]["plain_text_passwd"], password)

    def test_password_that_looks_like_a_document_does_not_override_keys(self):
        password = "x\nssh_pwauth: false\nusers: []"
        parsed = _parse(cloud_config_user("blueteam", password, "ssh-ed25519 AAA test"))
        self.assertEqual(list(parsed), ["users", "ssh_pwauth"])
        self.assertIs(parsed["ssh_pwauth"], True)
        self.assertEqual(len(parsed["users"]), 1)
        self.assertEqual(parsed["users"][0]["plain_text_passwd"], password)


if __name__ == "__main__":
    unittest.main()
