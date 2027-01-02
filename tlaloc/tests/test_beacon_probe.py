import time

from tests.helpers import DEFAULT_COMP, FakeC2, FakeSSH, base_cfg, make_ctx
from tlaloc.policy import Policy
from tlaloc.run import Loop

FIXTURE = str(DEFAULT_COMP)


class DeadC2(FakeC2):
    """A C2 whose beacons stopped answering: every task fails."""

    def task(self, box_id, command, timeout=120):
        self.tasks.append({"box": box_id, "command": command})
        return {"ok": False, "detail": f"no callback for {box_id}", "output": "",
                "task_id": None}


class ExplodingC2(FakeC2):
    def task(self, box_id, command, timeout=120):
        raise RuntimeError("c2 socket closed")


def _setup(tmp_path, fake_c2, **cfg_over):
    cfg = base_cfg(red={"assume_breach": "off"}, run={"host_guard": False}, **cfg_over)
    ctx = make_ctx(tmp_path, cfg=cfg, comp_dir=FIXTURE, ssh=FakeSSH(), c2=fake_c2,
                   compfile=False)
    ctx.world.ensure_event_start()
    policy = Policy(ctx.cfg, ctx.world, ctx.intel, sensors=ctx.sensors, rng=ctx.rng)
    policy.update_counts({t["team"]: (5, 0) for t in ctx.intel.teams()})
    ctx.policy = policy
    return ctx, policy


def _box(ctx):
    box = next(iter(ctx.intel.boxes()))
    return box, f"{box['box']}-{box['identifier']}"


def _state_entry(policy, ctx, ip):
    state = policy.clef_state(ctx)
    for team in state["teams"]:
        for entry in team["boxes"]:
            if entry["ip"] == ip:
                return entry
    raise AssertionError(f"no state entry for {ip}")


def test_probe_overrides_a_recent_callback_on_the_ledger(tmp_path):
    c2 = DeadC2({})
    ctx, policy = _setup(tmp_path, c2)
    box, box_id = _box(ctx)
    ctx.world.add_foothold(box["ip"], "ubuntu", "boxpw", "root", escalation="sudo")
    ctx.world.note_callback(box_id, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                            agent="poseidon")
    assert policy._channel_fresh(box["ip"]) is True       # the ledger alone says fresh
    Loop(ctx, policy=policy, sleeper=lambda _s: None).beacon_check()
    assert c2.tasks and c2.tasks[0]["box"] == box_id
    assert policy._channel_fresh(box["ip"]) is False      # the probe says dead
    entry = _state_entry(policy, ctx, box["ip"])
    assert entry["channel"] != "fresh"
    assert entry["access_methods"]["c2"] == "failed"


def test_probe_confirms_a_live_channel_the_ledger_cannot_see(tmp_path):
    c2 = FakeC2({})
    ctx, policy = _setup(tmp_path, c2)
    box, _ = _box(ctx)
    ctx.world.add_foothold(box["ip"], "ubuntu", "boxpw", "root", escalation="sudo")
    assert policy._channel_fresh(box["ip"]) is False      # no callback on record
    Loop(ctx, policy=policy, sleeper=lambda _s: None).beacon_check()
    assert policy._channel_fresh(box["ip"]) is True
    entry = _state_entry(policy, ctx, box["ip"])
    assert entry["channel"] == "fresh"
    assert entry["access_methods"]["c2"] == "ok"
    assert ctx.world.foothold(box["ip"])["access"]["c2_probe"]["ok"] is True


def test_probe_survives_a_channel_exception_and_records_dead(tmp_path):
    ctx, policy = _setup(tmp_path, ExplodingC2({}))
    box, _ = _box(ctx)
    ctx.world.add_foothold(box["ip"], "ubuntu", "boxpw", "root", escalation="sudo")
    ctx.world.note_callback(f"{box['box']}-{box['identifier']}",
                            time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()))
    Loop(ctx, policy=policy, sleeper=lambda _s: None).beacon_check()
    assert policy._channel_fresh(box["ip"]) is False
    assert ctx.world.foothold(box["ip"])["access"]["c2"] == "failed"


def test_probe_can_be_disabled_by_config(tmp_path):
    c2 = DeadC2({})
    ctx, policy = _setup(tmp_path, c2, c2={"probe_each_cycle": False})
    box, _ = _box(ctx)
    ctx.world.add_foothold(box["ip"], "ubuntu", "boxpw", "root", escalation="sudo")
    Loop(ctx, policy=policy, sleeper=lambda _s: None).beacon_check()
    assert c2.tasks == []


def test_step_probes_before_the_state_is_composed(tmp_path):
    c2 = DeadC2({})
    ctx, policy = _setup(tmp_path, c2)
    box, box_id = _box(ctx)
    ctx.world.add_foothold(box["ip"], "ubuntu", "boxpw", "root", escalation="sudo")
    ctx.world.note_callback(box_id, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()))
    class _StopDecider:
        def next_effect(self, *a, **k):
            raise RuntimeError("stop before the decision")

    pytest = __import__("pytest")
    with pytest.raises(RuntimeError):
        Loop(ctx, policy=policy, decider=_StopDecider(),
             sleeper=lambda _s: None).step()
    assert any(t["box"] == box_id for t in c2.tasks)
