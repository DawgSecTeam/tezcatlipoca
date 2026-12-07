"""A gcp box is never pointed at the estate's resolvers; the rewrite keeps its own command alive.

The estate profile's `knobs.box_dns` leads with the Proxmox LAN resolver, which no gcp VPC can
reach. The DNS rewrite writes resolv.conf first and then makes four more `sudo` calls, so on gcp
every one of them stalls on hostname resolution until the step times out — the deploy dies at
phase 4 with "DNS fix failed ... after 8 attempts" (live: run-abba4696, run-31b7d1da) while the
same comp's phase 4 passes on proxmox with identical code.
"""

import unittest
from unittest import mock

from common import utils


class BoxDnsByPlatform(unittest.TestCase):
    def test_gcp_uses_the_metadata_resolver_only(self):
        with mock.patch.object(utils.config, "active",
                              return_value=mock.Mock(knobs=mock.Mock(box_dns="10.0.0.1 1.1.1.1"))):
            self.assertEqual(utils.box_dns_servers("gcp"), ["169.254.169.254"])

    def test_the_gcp_rewrite_cannot_poison_itself(self):
        with mock.patch.object(utils.config, "active",
                              return_value=mock.Mock(knobs=mock.Mock(box_dns="10.0.0.1 1.1.1.1"))):
            cmd = utils.dns_fix_cmd("gcp")
        self.assertIn("169.254.169.254", cmd)
        self.assertNotIn("10.0.0.1", cmd)
        self.assertNotIn("1.1.1.1", cmd)

    def test_proxmox_still_uses_the_estate_profile(self):
        with mock.patch.object(utils.config, "active",
                              return_value=mock.Mock(knobs=mock.Mock(box_dns="10.0.0.1 1.1.1.1"))):
            self.assertEqual(utils.box_dns_servers("proxmox"), ["10.0.0.1", "1.1.1.1"])
            self.assertEqual(utils.box_dns_primary(), "10.0.0.1")

    def test_no_config_falls_back_to_public_resolvers(self):
        with mock.patch.object(utils.config, "active", side_effect=RuntimeError("no config")):
            self.assertEqual(utils.box_dns_servers(), list(utils.DEFAULT_BOX_DNS))


if __name__ == "__main__":
    unittest.main()
