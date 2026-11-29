"""sliver_ops — the engine-side install/configure step (no live C2)."""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from unittest.mock import patch

from red import sliver_ops as s  # noqa: E402


class Completed:
    def __init__(self, returncode=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = returncode, out, err


def comp(tmp, body=""):
    path = Path(tmp)
    (path / "Compfile").write_text("name demo\n" + body)
    return path


def test_the_install_pins_the_release_and_runs_the_daemon_on_red01():
    script = s.install_script("10.0.0.198")
    assert s.SLIVER_VERSION == "v1.7.8"
    assert "sliver-server_linux-amd64" in script
    assert "--lhost 10.0.0.198 --lport 31337" in script
    assert "systemctl restart sliver.service" in script
    # the Go/garble assets must exist before the first Generate, or a fresh
    # daemon rejects windows/amd64 as an "invalid compiler target"
    assert "unpack --force" in script


def test_the_transport_map_is_every_v1_7_transport_and_keeps_dns_separate():
    ports = s.transport_ports()
    assert set(ports) == {"mtls", "http", "https", "dns", "wg"}
    assert ports["dns"]["gateway"] == 53 and ports["dns"]["server"] == 5353
    assert ports["wg"]["proto"] == "udp"


def test_sliver_is_the_default_and_mythic_is_explicit():
    with tempfile.TemporaryDirectory() as tmp:
        path = comp(tmp, "red.c2 off\n")
        assert s.sliver_enabled(path) is False
        (path / "Compfile").write_text("name demo\n")
        assert s.sliver_enabled(path) is True
        (path / "Compfile").write_text("name demo\nred.c2_engine mythic\n")
        assert s.sliver_enabled(path) is False


def test_the_plan_names_red01_and_a_per_competition_dns_domain():
    with tempfile.TemporaryDirectory() as tmp:
        path = comp(tmp, "red.c2_dns_domain ops.demo\n")
        plan = s.c2_plan(path, red_ip="10.0.0.198", comp_id="Sliver Demo")
        assert plan["box"] == "10.0.0.198"
        assert plan["domain"] == "ops.demo."
        assert plan["ports"]["mtls"]["server"] == 8888


def test_the_c2_block_carries_ports_and_the_profile_path_never_a_secret():
    block = s.sliver_c2_block("/tmp", server="10.0.0.198", operation="demo",
                              domain="c2.demo.range", ports=s.transport_ports())
    assert block["engine"] == "sliver" and block["enabled"] is True
    assert block["operator_config"] == s.OPERATOR_CONFIG
    assert "password" not in repr(block) and "token" not in repr(block)


def test_build_servers_are_separate_ports_homes_and_profiles():
    with tempfile.TemporaryDirectory() as tmp:
        path = comp(tmp, "red.c2_build_servers 2\n")
        assert s.build_server_count(path) == 2
        specs = s.build_server_specs(path)
    assert [spec["port"] for spec in specs] == [31338, 31339]
    assert len({spec["home"] for spec in specs}) == 2
    assert len({spec["operator_config"] for spec in specs}) == 2
    block = s.sliver_c2_block("/tmp", server="10.0.0.198", operation="demo",
                              domain="c2.demo.range", ports=s.transport_ports(),
                              build_servers=s.build_servers_block("10.0.0.198", specs))
    assert [b["port"] for b in block["build_servers"]] == [31338, 31339]
    assert block["build_servers"][0]["base_url"] == "https://10.0.0.198:31338"


def test_a_build_server_runs_on_demand_and_never_at_boot():
    # A build-only Sliver server shares the main server's database, and a server restores its
    # persisted listeners when it starts: enabled at boot, it wins the race for the transport
    # ports and the implants that dial them check in nowhere the seed reads (kept range,
    # round 2 — mTLS was live on the wrong process).
    with tempfile.TemporaryDirectory() as tmp:
        specs = s.build_server_specs(comp(tmp, "red.c2_build_servers 2\n"))
    script = s.install_script("10.0.0.198", specs)
    assert "systemctl enable sliver.service\n" in script
    assert "systemctl disable sliver-build-1.service sliver-build-2.service" in script
    assert "systemctl restart sliver.service sliver-build-1.service " \
           "sliver-build-2.service" in script
    again = s.build_servers_script("10.0.0.198", specs)
    assert "systemctl disable sliver-build-1.service sliver-build-2.service" in again
    assert "enable --now" not in again


def test_build_server_count_defaults_to_one_and_caps_at_the_limit():
    with tempfile.TemporaryDirectory() as tmp:
        path = comp(tmp)
        assert s.build_server_count(path) == s.DEFAULT_BUILD_SERVERS
        (path / "Compfile").write_text("name demo\nred.c2_build_servers 99\n")
        assert s.build_server_count(path) == s.MAX_BUILD_SERVERS
        (path / "Compfile").write_text("name demo\nred.c2_build_servers 0\n")
        assert s.build_server_count(path) == 0


def test_prepare_runs_install_operator_and_returns_the_block():
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if len(calls) == 1:          # the daemon-liveness probe: not running yet
            return Completed(1, "")
        return Completed(0, "ok")

    with tempfile.TemporaryDirectory() as tmp:
        path = comp(tmp)
        result = s.prepare_sliver(path, box_ip="10.0.0.198", ssh_user="sysadmin",
                                  ssh_key="/k", runner=runner, log=None)
    assert result["ok"] is True, result
    assert result["c2"]["enabled"] is True
    assert result["reached"] == ["install", "operator"]
    assert all("sudo -n bash" in call[0][-1] for call in calls)


def test_a_failed_install_fails_the_step():
    def runner(argv, **kwargs):
        return Completed(1, "", "curl: (22)")

    with tempfile.TemporaryDirectory() as tmp:
        result = s.prepare_sliver(comp(tmp), box_ip="10.0.0.198",
                                  ssh_user="sysadmin", ssh_key="/k",
                                  runner=runner, log=None)
    assert result["ok"] is False
    assert any("curl" in d for d in result["degradations"])


def test_a_natted_box_binds_wildcard_while_operators_dial_the_public_ip():
    # gcp's external IP is 1:1 NAT — not an interface address — so the daemon must bind
    # 0.0.0.0 or systemd dies with "bind: cannot assign requested address" (live
    # 2026-11-29, scrim-one-gcp red01).
    script = s.install_script("104.197.76.67", bind_ip="0.0.0.0")
    assert "--lhost 0.0.0.0 --lport 31337" in script
    assert "104.197.76.67" not in script


def test_a_natted_operator_profile_is_rebuilt_against_loopback():
    # Presence is not correctness: an earlier attempt baked the public address into the
    # profile, and the box cannot dial its own NAT address.
    calls = []

    class _P:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(key, ip, script, **kw):
        calls.append(script)
        return _P()

    with patch.object(s, "_run", side_effect=fake_run), \
            patch.object(s, "sliver_running", return_value=True), \
            patch.object(s, "_remote_ok", return_value=True):
        s.prepare_sliver("/nonexistent-comp", box_ip="104.197.76.67", ssh_user="sysadmin",
                         ssh_key="k", bind_ip="0.0.0.0", plan={"box": "104.197.76.67", "operation": "test",
                                                              "ports": [], "domain": ""},
                         log=None)
    joined = " ".join(calls)
    assert "--lhost 127.0.0.1 --lport 31337" in joined
    assert "--lhost 104.197.76.67" not in joined


def test_the_red_rules_wait_for_an_engine_that_is_still_rebooting():
    # The engine's prepared restore point stops and restarts it; installing the red rules into
    # that window timed out and failed a fully deployed range (live 2026-11-29).
    from red import red01_ops
    calls = []

    class _P:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = ""
            self.stderr = ""

    def fake_run(cmd, **kw):
        calls.append(cmd)
        # first two dials fail (rebooting), the third answers, then the unit writes succeed
        return _P(1 if len(calls) <= 2 else 0)

    with patch.object(red01_ops, "_run", side_effect=fake_run), \
            patch("time.sleep", lambda *_: None):
        red01_ops.install_engine_rules("35.1.2.3", "k", engine_user="sysadmin",
                                       team_identifiers=["101"], platform="gcp")
    assert any("sysadmin@35.1.2.3" in " ".join(c) for c in calls[:3])
