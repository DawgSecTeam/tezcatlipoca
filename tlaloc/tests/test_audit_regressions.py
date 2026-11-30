"""Regression tests for tlaloc ROE gates, at_min ladder tiers, and in-flight min_standing caps."""

import copy

import pytest

from tests.helpers import DEFAULT_COMP, make_ctx
from tlaloc.config import DEFAULTS
from tlaloc.errors import GuardrailError
from tlaloc.exec.gate import Gate
from tlaloc.policy import Policy


def _policy(tmp_path, elapsed_min=0.0):
    ctx = make_ctx(tmp_path, comp_dir=str(DEFAULT_COMP))
    pol = Policy(ctx.cfg, ctx.world, ctx.intel, sensors=ctx.sensors, rng=ctx.rng)
    ctx.world.ensure_event_start()
    ctx.world.meta["event_start"] -= elapsed_min * 60.0
    ctx.world.save()
    return ctx, pol


def test_ladder_supports_at_min_and_at_pct(tmp_path):
    ctx, pol = _policy(tmp_path, elapsed_min=0.0)
    pol.red["duration_min"] = 60
    pol.duration_sec = 3600.0
    pol.red["ladder"] = {
        "enabled": True,
        "tiers": [
            {"name": "t0", "at_min": 0, "modes": ["stop"]},
            {"name": "t15", "at_min": 15, "modes": ["stop", "stop_mask"]},
            {"name": "t50pct", "at_pct": 0.50, "modes": ["stop", "stop_mask", "block_port"]},
        ],
    }
    assert pol.ladder()["name"] == "t0"
    ctx.world.meta["event_start"] -= 16 * 60.0
    assert pol.ladder()["name"] == "t15"
    ctx.world.meta["event_start"] -= 15 * 60.0
    assert pol.ladder()["name"] == "t50pct"


def test_can_impact_tracks_in_flight_takedowns_within_one_cycle(tmp_path):
    ctx, pol = _policy(tmp_path, elapsed_min=20.0)
    pol.red["caps"]["min_standing"] = 2
    pol.red["caps"]["max_down"] = 0
    box = ctx.intel.boxes()[0]
    team = box["team"]
    pol.update_counts({team: (3, 0)})
    ok1, _ = pol.can_impact(team)
    assert ok1 is True
    pol.note_cycle_impact(box["ip"], "nginx")
    ok2, reason = pol.can_impact(team)
    assert ok2 is False
    assert "standing" in reason


def test_gate_blocks_network_broadcast_and_platform_gateways():
    cfg_pve = copy.deepcopy(DEFAULTS)
    cfg_pve["run"]["gateway_octets"] = [1]
    proxmox_gate = Gate(cfg_pve, ["192.168.101.0/24"])

    cfg_gcp = copy.deepcopy(DEFAULTS)
    cfg_gcp["run"]["gateway_octets"] = [1, 2]
    gcp_gate = Gate(cfg_gcp, ["192.168.101.0/24"])

    for bad in ("192.168.101.0", "192.168.101.1", "192.168.101.255"):
        with pytest.raises(GuardrailError):
            proxmox_gate.ensure_target(bad)
    proxmox_gate.ensure_target("192.168.101.2")

    with pytest.raises(GuardrailError):
        gcp_gate.ensure_target("192.168.101.2")
    gcp_gate.ensure_target("192.168.101.3")


def test_gate_blocks_critical_path_destructive_commands_and_carriage_returns():
    gate = Gate(copy.deepcopy(DEFAULTS), ["192.168.101.0/24"])
    for bad in (
        "rm -rf /etc",
        "rm -f /boot/vmlinuz",
        "shred -u /etc/shadow",
        "truncate -s 0 /etc/passwd",
        "systemctl stop nginx\rrm -rf /",
    ):
        with pytest.raises(GuardrailError):
            gate.ensure_command(bad)
    gate.ensure_command("systemctl stop nginx")
