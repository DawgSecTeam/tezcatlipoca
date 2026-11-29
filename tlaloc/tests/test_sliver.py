"""Sliver C2: transport matrix, callback attribution and the client contract."""

import json
from pathlib import Path
from types import SimpleNamespace

from tlaloc.c2.sliver import (DEFAULT_PORTS, SliverClient, _box_id,
                              _transport_of)


def _cfg(**over):
    c2 = {"enabled": True, "engine": "sliver", "base_url": "https://10.0.0.50:31337",
          "operator_config": "/etc/tlaloc/sliver.cfg",
          "dns_domain": "c2.demo.range", "transports": {},
          "callback_max_age_sec": 120, "task_timeout_sec": 60,
          "timeout_sec": 30}
    c2.update(over)
    return {"c2": c2}


def test_every_transport_url_targets_the_team_gateway():
    c = SliverClient(_cfg(), channel=object())
    assert c.c2_url("mtls", gateway="192.168.150.1") == "mtls://192.168.150.1:8888"
    assert c.c2_url("http", gateway="192.168.150.1") == "http://192.168.150.1:8080"
    assert c.c2_url("https", gateway="192.168.150.1") == "https://192.168.150.1:8443"
    assert c.c2_url("dns", gateway="192.168.150.1") == (
        "dns://c2.demo.range?resolvers=192.168.150.1")
    assert c.c2_url("wg", gateway="192.168.150.1") == "wg://192.168.150.1:51820"
    assert c.c2_url("tcp-pivot", pivot_host="192.168.150.4") == (
        "tcppivot://192.168.150.4:9898")
    assert c.c2_url("named-pipe", box_id="web01-150") == (
        "namedpipe:///pipe/sliver-web01-150")


def test_build_name_carries_the_box_and_transport_back_to_the_callback():
    assert _box_id("web01-150-mtls") == "web01-150"
    assert _box_id("web01-150-named-pipe-beacon") == "web01-150"
    assert _transport_of("web01-150-https") == "https"
    assert _transport_of("web01-150-tcp-pivot-beacon") == "tcp-pivot"


class FakeRpc:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def unary_unary(self, method, request_serializer, response_deserializer):
        def call(request, metadata=(), timeout=None):
            from tlaloc.c2.sliver_proto.commonpb import common_pb2
            from tlaloc.c2.sliver_proto.clientpb import client_pb2
            if method.endswith("GetSessions"):
                return client_pb2.Sessions(Sessions=[
                    row for row, beacon in self.rows if not beacon])
            if method.endswith("GetBeacons"):
                return client_pb2.Beacons(Beacons=[
                    row for row, beacon in self.rows if beacon])
            return common_pb2.Empty()
        return call


def test_callbacks_are_keyed_by_box_and_match_their_build_name():
    from tlaloc.c2.sliver_proto.clientpb import client_pb2
    row = client_pb2.Session(ID="id-1", Name="web01-150-https",
                             Hostname="web01", Username="root", PID=7,
                             OS="linux", Transport="https", Filename="/x",
                             LastCheckin=1000)
    c = SliverClient(_cfg(), channel=FakeRpc([(row, False)]), now=lambda: 1001)
    record = c.callbacks()["web01-150"]
    assert record["name"] == "web01-150-https"
    assert record["transport"] == "https" and record["async"] is False
    assert record["external_id"] == "id-1"


def test_each_transport_keeps_its_own_callback_row_on_one_box():
    from tlaloc.c2.sliver_proto.clientpb import client_pb2
    rows = [(client_pb2.Session(ID=f"id-{t}", Name=f"web01-150-{t}",
                                OS="linux", Transport=t, LastCheckin=1000 + i),
             False)
            for i, t in enumerate(("mtls", "http", "dns"))]
    c = SliverClient(_cfg(), channel=FakeRpc(rows), now=lambda: 1001)
    assert set(c.callbacks_by_name()) == {
        "web01-150-mtls", "web01-150-http", "web01-150-dns"}
    # the per-box view stays one freshest channel; the per-name view proves coverage
    assert c.callbacks()["web01-150"]["transport"] == "dns"


def test_dns_keeps_the_gateway_port_separate_from_the_server_port():
    assert DEFAULT_PORTS["dns"]["gateway"] == 53
    assert DEFAULT_PORTS["dns"]["server"] == 5353


def test_channels_up_is_a_replant_skip_only_when_every_transport_checked_in(tmp_path):
    from tlaloc.c2.implant import Planter
    from tlaloc.c2.sliver import FakeSliver
    manifest = {"boxes": {
        "web01-150-mtls": {"name": "web01-150-mtls", "box": "web01-150",
                           "transport": "mtls", "plant": True},
        "web01-150-http": {"name": "web01-150-http", "box": "web01-150",
                           "transport": "http", "plant": True},
        "web01-150-dns": {"name": "web01-150-dns", "box": "web01-150",
                          "transport": "dns", "plant": False},
    }}
    callbacks = {"web01-150-mtls": {"name": "web01-150-mtls", "seen_at": 100,
                                    "agent": "mtls", "async": False},
                 "web01-150-http": {"name": "web01-150-http", "seen_at": 100,
                                    "agent": "http", "async": False}}
    ctx = SimpleNamespace(cfg={"c2": {"implant_spread": "full",
                                      "callback_max_age_sec": 120},
                               "run": {"comp_dir": str(tmp_path)}},
                          world=SimpleNamespace(note_callback=lambda *a, **k: None),
                          c2=FakeSliver(callbacks))
    planter = Planter(ctx, comp_dir=tmp_path, manifest=manifest, now=lambda: 100)
    assert planter.channels_up("web01-150") is True
    planter.ctx.c2 = FakeSliver({"web01-150-mtls": callbacks["web01-150-mtls"]})
    assert planter.channels_up("web01-150") is False


class FakePrepClient:
    def __init__(self):
        self.builds = []

    def ensure_listeners(self):
        return {"started": []}

    def build_payload(self, box_id, os_name="linux", transport="mtls",
                      gateway=None, domain=None, pivot_host=None, beacon=False,
                      debug=False):
        name = f"{box_id}-{transport}" + ("-beacon" if beacon else "")
        self.builds.append((box_id, transport, beacon))
        return {"uuid": f"u-{name}", "name": name, "box": box_id, "os": os_name,
                "transport": transport,
                "kind": "beacon" if beacon else "session",
                "callback": "x", "data": b"payload", "size": 7,
                "sha256": "0" * 64}


def test_the_payload_matrix_covers_every_transport_and_builds_beacons(tmp_path):
    from tlaloc import cli
    boxes = [
        {"box": "web01", "identifier": "150", "ip": "192.168.150.4",
         "windows": False},
        {"box": "win02", "identifier": "150", "ip": "192.168.150.3",
         "windows": True},
    ]
    ctx = SimpleNamespace(intel=SimpleNamespace(boxes=lambda: boxes))
    client = FakePrepClient()
    manifest = {"boxes": {}}
    cli._prep_sliver(ctx, client, Path(tmp_path), manifest, list(cli._transports_arg("all")))
    entries = manifest["boxes"].values()
    transports = {entry["transport"] for entry in entries}
    assert {"mtls", "http", "https", "dns", "wg", "tcp-pivot"} <= transports
    assert "named-pipe" in transports
    assert any(entry["kind"] == "beacon" for entry in entries)
    assert all(entry["plant"] is False for entry in entries
               if entry["transport"] in ("named-pipe", "tcp-pivot")
               or entry["kind"] == "beacon")
    assert any(entry["plant"] is True for entry in entries)
    # One file per entry, and the payload bytes never ride the JSON manifest.
    for entry in entries:
        assert (Path(tmp_path) / entry["file"]).exists()
        assert "data" not in entry
    json.dumps(manifest)


def test_parallel_prep_splits_jobs_across_build_servers(tmp_path):
    from tlaloc import cli
    boxes = [
        {"box": "web01", "identifier": "150", "ip": "192.168.150.4",
         "windows": False},
        {"box": "win02", "identifier": "150", "ip": "192.168.150.3",
         "windows": True},
    ]
    main, extra = FakePrepClient(), FakePrepClient()
    ctx = SimpleNamespace(intel=SimpleNamespace(boxes=lambda: boxes),
                          c2_builders=[main, extra])
    manifest = {"boxes": {}}
    cli._prep_sliver(ctx, main, Path(tmp_path), manifest, ["mtls"])
    # 2 boxes x (session + beacon), split round-robin across the two servers
    assert len(manifest["boxes"]) == 4
    assert main.builds and extra.builds
    assert all(build[1] == "mtls" for build in main.builds + extra.builds)


def test_wg_builds_are_pinned_to_the_main_server(tmp_path):
    from tlaloc import cli
    boxes = [
        {"box": "web01", "identifier": "150", "ip": "192.168.150.4",
         "windows": False},
        {"box": "win02", "identifier": "150", "ip": "192.168.150.3",
         "windows": True},
    ]
    main, extra = FakePrepClient(), FakePrepClient()
    ctx = SimpleNamespace(intel=SimpleNamespace(boxes=lambda: boxes),
                          c2_builders=[main, extra])
    manifest = {"boxes": {}}
    cli._prep_sliver(ctx, main, Path(tmp_path), manifest, ["wg"])
    # WG peers live in the generating server; the listener is on the main only
    assert main.builds and not extra.builds
    assert all(build[1] == "wg" for build in main.builds)
    assert len(manifest["boxes"]) == 2


def test_mythic_transports_are_validated_against_mythics_list():
    """The Mythic prep command defaults to `http,webhook`; validating that against
    Sliver's TRANSPORTS rejected the engine's own default before it could build."""
    import pytest
    from tlaloc import cli
    from tlaloc.errors import ConfigError
    assert cli._transports_arg("http,webhook", "mythic") == ["http", "webhook"]
    assert cli._transports_arg("all", "mythic") == ["http", "webhook"]
    with pytest.raises(ConfigError):
        cli._transports_arg("http,webhook", "sliver")


def test_release_listeners_gives_up_only_the_transport_jobs():
    calls = []

    def fake_call(method, request, response_type, timeout=None):
        calls.append((method, getattr(request, "ID", None)))
        if method == "GetJobs":
            return SimpleNamespace(Active=[SimpleNamespace(Name="mtls", ID=7),
                                           SimpleNamespace(Name="socks", ID=8)])
        return SimpleNamespace()

    client = SliverClient(_cfg())
    client._call = fake_call
    assert client.release_listeners() == ["mtls"]
    assert calls == [("GetJobs", None), ("KillJob", 7)]


def test_the_main_server_reclaims_the_listeners_before_reconciling(monkeypatch):
    """Build-only servers share the server database, so after a reboot one of them can
    restore the persisted listeners before the main daemon does — and the implants that dial
    it check in where nothing reads them. Reconciling has to take the ports back first."""
    from tlaloc.c2 import sliver as sl

    class Builder:
        def __init__(self):
            self.released = False

        def release_listeners(self):
            self.released = True
            return ["mtls"]

    builder = Builder()
    monkeypatch.setattr(sl, "build_server_client", lambda cfg, spec, log=None: builder)
    calls = []

    def fake_call(method, request, response_type, timeout=None):
        calls.append(method)
        return SimpleNamespace(Active=[]) if method == "GetJobs" else SimpleNamespace()

    client = SliverClient(_cfg(build_servers=[{"base_url": "https://10.0.0.50:31338",
                                              "operator_config": "/etc/tlaloc/b1.cfg"}]))
    client._call = fake_call
    result = client.ensure_listeners()
    assert builder.released is True
    assert calls[0] == "GetJobs"
    assert sorted(result["started"]) == ["dns", "http", "https", "mtls", "wg"]
    assert result["released"] == ["mtls"]

def test_a_build_server_that_cannot_be_read_is_reported_not_logged(monkeypatch):
    # The release path used to call `self.log(...)`, an EventLog object rather than a function:
    # the first reset that hit a down build server died there instead of reconciling.
    from tlaloc.c2 import sliver as sl

    def boom(cfg, spec, log=None):
        raise OSError("connection refused")

    monkeypatch.setattr(sl, "build_server_client", boom)

    def fake_call(method, request, response_type, timeout=None):
        return SimpleNamespace(Active=[]) if method == "GetJobs" else SimpleNamespace()

    client = SliverClient(_cfg(build_servers=[{"base_url": "https://10.0.0.50:31338"}]))
    client._call = fake_call
    result = client.ensure_listeners()
    assert result["released"] == []
    assert result["build_servers_silent"] == ["https://10.0.0.50:31338: OSError"], result


def test_the_callback_host_follows_the_platforms_engine_octet(tmp_path):
    # gcp's fabric owns each subnet's .1; the engine — which DNATs callbacks to red01 — sits at
    # .2. A matrix frozen against .1 dialled the VPC gateway and every check-in was lost.
    import types
    from tlaloc import cli
    from tlaloc.c2 import sliver as sliver_client
    built = []

    class _Client:
        def __init__(self, *_a, **_k):
            self.ports = {"mtls": {"server": 8888}}

        def ensure_listeners(self):
            return None

        def build_payload(self, box_id, os_name, *, transport, gateway=None,
                          pivot_host=None, beacon=False):
            built.append(gateway)
            return {"name": f"{box_id}-{transport}", "callback": f"mtls://{gateway}:8888",
                    "file": f"{box_id}-{transport}.bin", "data": b"", "box": box_id,
                    "os": os_name, "transport": transport, "kind": "session"}

    intel = types.SimpleNamespace(boxes=lambda: [
        {"box": "web01", "identifier": "101", "windows": False, "ip": "192.168.101.5"}])
    out = tmp_path / "payloads"
    out.mkdir()
    cli._prep_sliver(types.SimpleNamespace(
        cfg={"c2": {"gateway_octet": "2"}}, intel=intel), _Client(), out,
        {"boxes": {}}, ["mtls"], write=False)
    assert set(built) == {"192.168.101.2"}, built
