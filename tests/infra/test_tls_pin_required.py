"""Unpinned TLS is refused on the estate channel and on the console WSS (a configured pin must
reach both; the offline suite's TEZ_TEST_OFFLINE marker is the only bypass)."""

import hashlib
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from estate import config
from infra import client, console


def _online():
    env = dict(os.environ)
    env.pop("TEZ_TEST_OFFLINE", None)
    return mock.patch.dict(os.environ, env, clear=True)


class ProxmoxTlsGateTest(unittest.TestCase):
    def test_unpinned_https_is_refused(self):
        with _online(), self.assertRaises(config.ConfigError) as raised:
            client.proxmox_request("GET", "https://pve.example:8006/api2/json/version")
        self.assertIn("tls_fingerprint", str(raised.exception))

    def test_pinned_https_is_allowed(self):
        previous = config.active().activate({"proxmox.tls_fingerprint": "aa" * 32})
        try:
            with _online(), mock.patch.object(
                    client, "_proxmox_session") as session_factory:
                session_factory.return_value = mock.Mock(request=mock.Mock(return_value="ok"))
                self.assertEqual(
                    client.proxmox_request("GET", "https://pve.example:8006/api2/json/version"), "ok")
                self.assertEqual(session_factory.call_args[0][0], "aa" * 32)
        finally:
            config.active().deactivate(previous)

    def test_ca_bundle_is_an_accepted_pin_replacement(self):
        previous = config.active().activate({"proxmox.ca_bundle": "/etc/pve/root-ca.pem"})
        try:
            with _online(), mock.patch.object(client, "_proxmox_session") as session_factory:
                session_factory.return_value = mock.Mock(request=mock.Mock(return_value="ok"))
                client.proxmox_request("GET", "https://pve.example:8006/api2/json/version")
                self.assertEqual(session_factory.call_args[0][0], "")
                self.assertEqual(session_factory.call_args[0][1], "/etc/pve/root-ca.pem")
        finally:
            config.active().deactivate(previous)


class ConsoleWssTest(unittest.TestCase):
    class _Sock:
        def __init__(self, der):
            self._der = der

        def getpeercert(self, binary_form=False):
            return self._der

    class _Ws:
        def __init__(self, der):
            self.sock = ConsoleWssTest._Sock(der)

    def test_fingerprint_must_match_the_peer_certificate(self):
        der = b"certificate-bytes"
        digest = hashlib.sha256(der).hexdigest()
        console._verify_peer_fingerprint(self._Ws(der), ":".join(
            digest[i:i + 2] for i in range(0, len(digest), 2)))
        with self.assertRaises(OSError):
            console._verify_peer_fingerprint(self._Ws(der), "00" * 32)

    def test_no_peer_certificate_is_refused(self):
        with self.assertRaises(OSError):
            console._verify_peer_fingerprint(self._Ws(None), "00" * 32)

    def test_wss_sslopt_uses_the_ca_bundle_when_configured(self):
        import ssl
        self.assertEqual(console._wss_sslopt("/etc/pve/root-ca.pem")["cert_reqs"],
                         ssl.CERT_REQUIRED)
        self.assertEqual(console._wss_sslopt("")["cert_reqs"], ssl.CERT_NONE)


if __name__ == "__main__":
    unittest.main()
