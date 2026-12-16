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


def test_a_cap_decision_fails_closed_without_a_fresh_scoreboard(tmp_path):
    """F-043: no counts means the ROE floors are unenforceable — refuse the impact."""
    ctx, pol = _policy(tmp_path, elapsed_min=20.0)
    pol.update_counts({})           # the scoreboard never answered
    ok, why = pol.can_impact("Blue1")
    assert ok is False and "scoreboard" in why


def test_the_per_team_impact_cap_counts_landed_impacts(tmp_path):
    """F-043: §4.2's `impact_cap_per_team` is enforced as a per-team landed-impact cap."""
    ctx, pol = _policy(tmp_path, elapsed_min=20.0)
    pol.red["caps"]["impact_cap_per_team"] = 2
    box = ctx.intel.boxes()[0]
    team = box["team"]
    pol.update_counts({team: (6, 0)})
    assert pol.can_impact(team)[0] is True
    ctx.world.add_impact(box["ip"], "nginx", "stop", team=team)
    assert pol.can_impact(team)[0] is True
    ctx.world.add_impact(box["ip"], "mysql", "stop", team=team)
    ok, why = pol.can_impact(team)
    assert ok is False and "impact cap" in why


def test_stale_scoreboard_counts_are_refused_not_silently_used(tmp_path):
    """F-043: past STALE_AFTER_SEC the cap picture is unknown, so no counts are returned."""
    from tests.helpers import base_cfg, make_intel
    from tlaloc.sensors import STALE_AFTER_SEC, Sensors
    now = [1000.0]
    sensors = Sensors(base_cfg(), make_intel(DEFAULT_COMP), now=lambda: now[0])
    sensors.last_map = {"Blue1": {"web01-http": True, "web01-ssh": True}}
    sensors.last_poll_at = 1000.0
    assert sensors.counts() == {"Blue1": (2, 0)}
    now[0] += STALE_AFTER_SEC + 1
    assert sensors.counts() == {}


def test_a_roster_entry_outside_the_gate_is_a_visible_abort(tmp_path):
    """F-043: a comp-authored box ip the gate can never allow must abort once, not
    raise out of the first effect into a systemd restart loop."""
    import json as _json
    from tests.helpers import base_cfg
    from tlaloc.errors import RosterError
    from tlaloc.run import build_context
    comp = tmp_path / "comp"
    comp.mkdir()
    (comp / "teams.json").write_text(_json.dumps({"Blue1": {"identifier": 1}}))
    (comp / "boxes.json").write_text(_json.dumps([
        {"name": "web01", "last_octet": 10},
        {"name": "bad", "ip": "192.168.1.1"}]))       # a team gateway address
    cfg = base_cfg()
    cfg["run"]["state_dir"] = str(tmp_path / "state")
    with pytest.raises(RosterError) as excinfo:
        build_context(cfg, comp_dir=str(comp))
    assert "bad" in str(excinfo.value) and "192.168.1.1" in str(excinfo.value)


def test_the_cli_maps_a_roster_abort_to_a_non_restarting_exit(monkeypatch):
    """Exit 3 pairs with the unit's RestartPreventExitStatus=3: visible, not a loop."""
    from tlaloc import cli
    from tlaloc.errors import RosterError

    def boom(*_args, **_kwargs):
        raise RosterError("intel roster carries target 192.168.1.1")

    monkeypatch.setattr(cli.run_mod, "run_event", boom)
    assert cli.main(["run"]) == 3


def test_the_unit_does_not_restart_a_roster_abort():
    from pathlib import Path
    unit = Path(__file__).resolve().parents[1] / "systemd" / "tlaloc.service"
    assert "RestartPreventExitStatus=3" in unit.read_text()


def test_a_compfile_cap_of_one_is_a_count_not_a_bool(tmp_path):
    # _TRUE_FALSE eats "0"/"1" YAML-1.1-style before the int parse; caps are counts, and
    # validate refused the bool, so every deploy planting `red.caps.max_down 1` died in
    # c2-prep (badauto-smoke-1box readiness run, 2026-12-16).
    from tlaloc.config import apply_compfile
    (tmp_path / "Compfile").write_text(
        "red.caps.max_down 1\nred.caps.impact_cap_per_team 0\n", encoding="utf-8")
    cfg = apply_compfile(copy.deepcopy(DEFAULTS), tmp_path)
    caps = cfg["red"]["caps"]
    assert caps["max_down"] == 1 and not isinstance(caps["max_down"], bool)
    assert caps["impact_cap_per_team"] == 0 and not isinstance(caps["impact_cap_per_team"],
                                                               bool)
