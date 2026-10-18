"""realm_c2_ops — offline unit tests.

No live range and no network: subprocess is mocked, so these prove the knob
parsing, the derived bad-auto config, the systemd unit generation (every
transport + MCP), the provision script's guards, and the staging/provision
control flow.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from red import realm_c2_ops as rc  # noqa: E402


def _comp(d, extra=""):
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    (d / "Compfile").write_text(f"name t\n{extra}")
    return d


class KnobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tz-realmc2-knobs-")


    def test_overrides(self):
        k = rc.compfile_knobs(_comp(
            self.tmp,
            "realm_c2_local 0\nrealm_c2_repo https://example.com/realm.git\n"
            "realm_c2_go_version 1.27.0\nrealm_c2_implant_host 10.9.9.1\n"))
        self.assertFalse(k["enabled"])
        self.assertEqual(k["repo"], "https://example.com/realm.git")
        self.assertEqual(k["go_version"], "1.27.0")
        self.assertEqual(k["implant_host"], "10.9.9.1")


class LocalConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tz-realmc2-cfg-")
        # The comp's OWN config is the base (per-run isolation): no sibling
        # checkout file is read, backed up, or restored by these tests.
        self.comp_cfg = Path(self.tmp) / ".badauto-config.yaml"
        # callback_ip derives from teams.json; every prepare_local_c2 test needs one
        self.write_teams(120)

    def write_teams(self, ident):
        (Path(self.tmp) / "teams.json").write_text(
            '{"team1": {"identifier": %d, "name": "Team One"}}' % ident)

    def test_build_local_c2_config_retargets_at_red01(self):
        self.comp_cfg.write_text(
            "realm:\n  enabled: true\n  c2_ip: 10.0.0.117\n  base_url: http://10.0.0.117:8000\n"
            "deploy:\n  red_ip: 10.0.0.199\n")
        cfg = rc.build_local_c2_config("10.0.0.198", comp_dir=self.tmp)
        self.assertEqual(cfg["realm"]["c2_ip"], "10.0.0.198")
        self.assertEqual(cfg["realm"]["base_url"], "http://10.0.0.198:8000")
        self.assertEqual(cfg["realm"]["verify_url"], "http://10.0.0.198:8000")
        self.assertEqual(cfg["deploy"]["red_ip"], "10.0.0.198")



    def test_prepare_local_c2_writes_the_comps_own_config(self):
        self.comp_cfg.write_text("realm:\n  enabled: true\n")
        path, realm = rc.prepare_local_c2(self.tmp, "10.0.0.198")
        self.assertEqual(path.parent, Path(self.tmp))
        self.assertEqual(path.name, ".badauto-config.yaml")
        self.assertEqual(realm["c2_ip"], "10.0.0.198")


    def test_operator_transport_overrides_survive_synthesis(self):
        self.comp_cfg.write_text(
            "realm:\n  enabled: true\n  transports:\n    http1:\n      c2_port: 9001\n")
        _, realm = rc.prepare_local_c2(self.tmp, "10.0.0.198")
        self.assertEqual(realm["transports"]["http1"],
                         {"gw_port": 8001, "c2_port": 9001})
        self.assertEqual(sorted(realm["transports"]),
                         ["dns", "grpc", "http1", "icmp", "quic"])

    def test_prepare_local_c2_refuses_without_a_derivable_callback_ip(self):
        """No teams.json -> no callback_ip -> beacons would aim at nothing. The
        deploy must refuse loudly, not warn-and-continue into a dark C2."""
        self.comp_cfg.write_text("realm:\n  enabled: true\n")
        (Path(self.tmp) / "teams.json").unlink()
        with self.assertRaises(ValueError) as caught:
            rc.prepare_local_c2(self.tmp, "10.0.0.198")
        self.assertIn("callback_ip", str(caught.exception))

    def test_missing_local_c2_keys_is_the_dark_c2_test(self):
        self.assertEqual(rc.missing_local_c2_keys({}), ["transports", "callback_ip"])
        self.assertEqual(rc.missing_local_c2_keys({"transports": {}}),
                         ["transports", "callback_ip"])       # empty = none configured
        self.assertEqual(rc.missing_local_c2_keys(
            {"transports": {"grpc": {}}, "callback_ip": "172.31.120.1"}), [])

    def test_engine_ip_comes_from_the_comps_credentials_file(self):
        """Same source bad-auto reads: the published scoreboard URL."""
        (Path(self.tmp) / "credentials.txt").write_text(
            "Competition: scrim-one\nScoreboard:  http://10.0.0.248\nadmin  pw\n")
        self.assertEqual(rc.engine_ip_for(self.tmp), "10.0.0.248")




class UnitGenerationTests(unittest.TestCase):


    def test_dns_domain_is_validated(self):
        with self.assertRaises(ValueError):
            rc.redirector_units({"transports": {"dns": {"domain": "bad domain;rm"}}})


    def test_provision_script_validates_inputs(self):
        with self.assertRaises(ValueError):
            rc.provision_script({}, repo="http://insecure.example/x.git")
        with self.assertRaises(ValueError):
            rc.provision_script({}, go_version="1.26")



class _CP:
    def __init__(self, returncode=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = returncode, out, err


def _relay_pull(ssh_key, host, src, gz, timeout=None):
    """Stand-in for _gzip_pull: writes the local .gz the real one streams."""
    Path(gz).write_bytes(b"gz-bytes")
    return _CP(0)


def _relay_patches():
    """Context-manager triple mocking a successful gzip relay (pull/push/sha)."""
    return (mock.patch.object(rc, "_gzip_pull", side_effect=_relay_pull),
            mock.patch.object(rc, "_gunzip_push", return_value=_CP(0)),
            mock.patch.object(rc, "_sha256_on", return_value="a" * 64))


class BashUnitTests(unittest.TestCase):
    """The unit-writing section is run in REAL bash: the quoted heredoc blocks
    expansion, so only the sed swap can put the live DB password in the unit."""

    @staticmethod
    def _section():
        """The generated unit-writing slice, made self-contained: the prologue
        (package installs, daemon-reload) is not part of a unit test."""
        script = rc.provision_script({"c2_port": 8000})
        lines = script.splitlines()
        start = next(i for i, l in enumerate(lines)
                     if l.startswith('say "writing systemd --user units"'))
        end = next(i for i, l in enumerate(lines) if "loginctl enable-linger" in l)
        prelude = (
            'set -euo pipefail\n'
            'say() { echo "[realm-c2] $*"; }\n'
            'REALM_DIR="$HOME/realm"\n'
            'BIN="$REALM_DIR/tavern_updated"\n'
            'UDIR="$HOME/.config/systemd/user"\n'
            ': "${DBPW:?DBPW env var must carry the tavern DB password}"\n'
        )
        return prelude + "\n".join(lines[start:end])

    def setUp(self):
        if not shutil.which("bash"):
            self.skipTest("bash not available")

    def test_units_land_with_the_live_password_not_the_placeholder(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory(prefix="tz-realmc2-bash-") as tmp:
            env = {**os.environ, "HOME": tmp, "DBPW": "deadbeefcafe1234"}
            run = subprocess.run(["bash", "-c", self._section()], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            unit_dir = Path(tmp) / ".config" / "systemd" / "user"
            tavern = (unit_dir / "tavern.service").read_text()
            names = sorted(p.name for p in unit_dir.iterdir())
            mode = (unit_dir / "tavern.service").stat().st_mode & 0o777
        self.assertIn("MYSQL_PASSWD=deadbeefcafe1234", tavern)
        self.assertNotIn(rc.DBPW_PLACEHOLDER, tavern)
        self.assertNotIn("$DBPW", tavern)                      # never a literal
        self.assertIn("Environment=ENABLE_AI_MCP=1", tavern)
        self.assertEqual(mode, 0o600)                          # password-bearing file
        self.assertEqual(names, ["tavern-dns-redirector.service",
                                 "tavern-http1-redirector.service",
                                 "tavern-icmp-redirector.service",
                                 "tavern-quic-redirector.service",
                                 "tavern.service"])

    def test_script_refuses_to_run_without_the_db_password(self):
        """Guarded before any apt/clone: an empty DBPW must not create a DB user
        with an empty password."""
        import os
        import subprocess
        with tempfile.TemporaryDirectory(prefix="tz-realmc2-nodbpw-") as tmp:
            env = {k: v for k, v in os.environ.items() if k != "DBPW"}
            env["HOME"] = tmp
            run = subprocess.run(["bash", "-c", rc.provision_script({})],
                                 env=env, capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("DBPW", run.stderr + run.stdout)


class PubkeyTests(unittest.TestCase):
    """The server key every planted beacon must encrypt to (IMIX_SERVER_PUBKEY)."""

    JOURNAL = ('time=2026-10-09T02:39:15Z level=INFO msg="public key: '
               'grXG751R6OJm07dagC9m0iSlvWmSHGuGa+4XHRrY5E4="')
    PK = "grXG751R6OJm07dagC9m0iSlvWmSHGuGa+4XHRrY5E4="

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tz-realmc2-pk-")



    def test_pubkey_read_retries_a_first_provision_race(self):
        """Tavern logs its key a few seconds after the units start, so the first read
        right after provisioning finds nothing — without the retry the beacons are
        planted with no key and never register (caught live)."""
        answers = [_CP(0, out="(no key yet)"), _CP(0, out="(still nothing)"),
                   _CP(0, out=self.JOURNAL)]
        with mock.patch.object(rc, "_ssh", side_effect=answers) as ssh, \
             mock.patch.object(rc.time, "sleep") as slept:
            self.assertEqual(rc.tavern_pubkey("10.0.0.198", "key"), self.PK)
        self.assertEqual(ssh.call_count, 3)
        self.assertEqual(slept.call_count, 2)


    def test_successful_provision_reports_and_pushes_the_pubkey(self):
        pulls, push_, shas = _relay_patches()
        with pulls, push_, shas, \
             mock.patch.object(rc, "_ssh", return_value=_CP(0, out=self.JOURNAL)) as ssh:
            out = rc.provision_realm_c2(self.tmp, "10.0.0.198", "key", {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["pubkey"], self.PK)
        self.assertTrue(any("base64 -d" in str(c) for c in ssh.call_args_list))


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tz-realmc2-exec-")

    @staticmethod
    def _relay_mocks(pull_rc=0, pull_err=b"", sha="a" * 64):
        """Mocks for the gzip relay: successful legs, matching hashes. The pull
        mock writes the local .gz (the real one streams ssh stdout into it)."""
        def _pull(ssh_key, host, src, gz, timeout=None):
            if pull_rc == 0:
                return _relay_pull(ssh_key, host, src, gz, timeout=timeout)
            return _CP(pull_rc, err=pull_err)
        pull = mock.Mock(side_effect=_pull)
        push = mock.Mock(return_value=_CP(0))
        sha_on = mock.Mock(return_value=sha)
        return pull, push, sha_on


    def test_relay_streams_gzip_on_the_wire(self):
        """~18 MB at ~30 KB/s cannot survive an scp leg; the relay helpers must
        stream gzip both directions (compressed bytes, never the raw file)."""
        fake = mock.Mock(return_value=_CP(0))
        with mock.patch.object(rc.subprocess, "run", fake), \
             tempfile.TemporaryDirectory(prefix="tz-relay-") as d:
            gz = Path(d) / "imix.gz"
            gz.write_bytes(b"gz-bytes")
            rc._gzip_pull("key", "10.0.0.117", "realm/implants/imix", gz)
            rc._gunzip_push("key", "10.0.0.198", gz, "/tmp/.realm-c2-stage/imix")
        pull_cmd = fake.call_args_list[0][0][0]
        push_cmd = fake.call_args_list[1][0][0]
        self.assertIn("gzip -c", " ".join(pull_cmd))
        self.assertIn("realm/implants/imix", " ".join(pull_cmd))
        self.assertIn("gunzip -c", " ".join(push_cmd))
        self.assertIn("/tmp/.realm-c2-stage/imix", " ".join(push_cmd))
        self.assertIsNotNone(fake.call_args_list[0].kwargs["stdout"])   # pull -> file
        self.assertIsNotNone(fake.call_args_list[1].kwargs["stdin"])    # push <- file


    def test_stage_implants_honours_the_configured_install_dir(self):
        """bad-auto's realm_plant reads install_dir from its staged config, so the
        relay must land the binaries in THAT dir or the plants refuse."""
        pull, push, sha_on = self._relay_mocks()
        with mock.patch.object(rc, "_gzip_pull", pull), \
             mock.patch.object(rc, "_gunzip_push", push), \
             mock.patch.object(rc, "_sha256_on", sha_on), \
             mock.patch.object(rc, "_ssh", return_value=_CP(0)) as ssh, \
             mock.patch.object(rc.time, "sleep"):
            out = rc.stage_implants("key", "10.0.0.198", "10.0.0.117",
                                    {"install_dir": "/opt/custom-realm"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["install_dir"], "/opt/custom-realm")
        self.assertIn("/opt/custom-realm", ssh.call_args_list[-1][0][2])



    def test_stage_implants_sha_mismatch_fails_closed(self):
        """A relay that silently corrupts the implant must never report ok — the
        sha256 comparison is the only proof the binary survived the wire."""
        pull, push, sha_on = self._relay_mocks()
        sha_on.side_effect = ["a" * 64, "b" * 64]     # src hash, then dst differs
        with mock.patch.object(rc, "_gzip_pull", pull), \
             mock.patch.object(rc, "_gunzip_push", push), \
             mock.patch.object(rc, "_sha256_on", sha_on), \
             mock.patch.object(rc.time, "sleep"):
            out = rc.stage_implants("key", "10.0.0.198", "10.0.0.117")
        self.assertFalse(out["ok"])
        self.assertIn("sha256 mismatch", out["error"])



    def test_provision_timeout_is_caught(self):
        """A hung ssh at ANY step (staging or the provision script) comes back
        as a summary, never as an exception — the module documents never-raise."""
        import subprocess as sp
        pulls, push_, shas = _relay_patches()
        with pulls, push_, shas, \
             mock.patch.object(rc, "_ssh",
                               side_effect=sp.TimeoutExpired(cmd="ssh", timeout=1)):
            out = rc.provision_realm_c2(self.tmp, "10.0.0.198", "key", {})
        self.assertFalse(out["ok"])
        self.assertIn("timed out", out["error"])
        self.assertFalse(out["implants"]["ok"])

    def test_staging_timeout_still_provisions_the_server(self):
        """Staging only relays prebuilt implants: if it times out the tavern is
        still built — the warning names the staging failure only."""
        import subprocess as sp

        def _push(*a, **k):
            raise sp.TimeoutExpired(cmd="ssh", timeout=900)

        with mock.patch.object(rc, "_gzip_pull", side_effect=_relay_pull), \
             mock.patch.object(rc, "_sha256_on", return_value="a" * 64), \
             mock.patch.object(rc, "_gunzip_push", side_effect=_push), \
             mock.patch.object(rc.time, "sleep"), \
             mock.patch.object(rc, "_ssh", return_value=_CP(0, out="[realm-c2] OK")):
            out = rc.provision_realm_c2(self.tmp, "10.0.0.198", "key", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["implants"]["ok"])
        self.assertIn("timed out", out["implants"]["error"])


if __name__ == "__main__":
    unittest.main()
