"""A compiled packet can be loaded, minted and verified offline."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from config import packet_ops  # noqa: E402
from test_packet_compile import PROFILE
from deploy_lib import inputs as dl_inputs  # noqa: E402
from deploy_lib import secrets as dl_secrets  # noqa: E402
from deploy_lib.context import DeployContext  # noqa: E402
from deploy_lib.phases import finish  # noqa: E402
from verifier import packet as vpacket  # noqa: E402

class PacketPipelineOffline(unittest.TestCase):
    def test_compiled_credentials_roundtrip_through_deploy_and_verify(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "packet.yaml"
            path.write_text(PROFILE)
            profile = packet_ops.load_profile(path)
            comp, _, _ = packet_ops.compile_profile(path, root)
            dctx = DeployContext(state_path=comp / "estate-state.json", previous_state={},
                                 resuming=False, state={"last_phase": 0},
                                 teams={"team1": {"identifier": "101", "password": "tp"}},
                                 number_of_teams=1, run_id="run-0badf00d", engine_vmid=1000)
            dl_inputs.load_competition_spec(dctx, comp)
            dl_inputs.load_competition_inputs(dctx, comp)
            with patch("builtins.print"):
                dl_secrets.mint_competition_secrets(dctx)
            creds = profile["credentials"]
            self.assertEqual(dctx.box_password, creds["box_password"])
            self.assertEqual(dctx.box_creds, creds["credlists"]["linux"])
            self.assertEqual(dctx.domain_creds, creds["credlists"].get("domain"))

            ctx = SimpleNamespace(
                name=dctx.name, scoring_ip="10.0.0.9", admin_password=dctx.admin_password,
                scoring_password=dctx.scoring_password, packet_pw=dctx.packet_pw,
                inject_password=dctx.inject_password, teams=dctx.teams,
                box_username=dctx.box_username, box_password=dctx.box_password,
                box_creds=dctx.box_creds, domain_creds=dctx.domain_creds, comp_dir=comp,
                state={})
            finish.write_credentials_file(ctx)
            self.assertEqual((comp / "credentials.txt").stat().st_mode & 0o777, 0o600)
            with patch("builtins.print"):
                self.assertTrue(vpacket.check_packet_creds(comp, profile))

            # a rotated password is exactly what the gate must catch
            text = (comp / "credentials.txt").read_text().splitlines()
            tampered = [l.rsplit(" ", 1)[0] + " rotated-x" if l.startswith("box-login") else l
                        for l in text]
            (comp / "credentials.txt").write_text("\n".join(tampered) + "\n")
            with patch("builtins.print"):
                self.assertFalse(vpacket.check_packet_creds(comp, profile))
            # a missing credlist line fails too
            dropped = [l for l in text if not l.startswith("box-credlist-")]
            (comp / "credentials.txt").write_text("\n".join(dropped) + "\n")
            with patch("builtins.print"):
                self.assertFalse(vpacket.check_packet_creds(comp, profile))




if __name__ == "__main__":
    unittest.main()
