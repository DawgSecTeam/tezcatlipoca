from tests.helpers import DEFAULT_COMP, FakeSSH, base_cfg, make_ctx, make_intel
from tlaloc.seed import _run_stage

FIXTURE = str(DEFAULT_COMP)


def _ctx(tmp_path, ssh=None):
    cfg = base_cfg(red={"assume_breach": "full"})
    return make_ctx(tmp_path, cfg=cfg, comp_dir=FIXTURE, ssh=ssh or FakeSSH(),
                    compfile=False)


def test_default_credentials_is_the_deployed_box_pair():
    intel = make_intel(FIXTURE)
    box = intel.boxes()[0]
    user, pw = intel.default_credentials(box["ip"])
    assert pw == "boxpw-1"
    assert (user == "Administrator") == bool(box["windows"])


def test_assume_breach_access_lands_with_one_attempt(tmp_path):
    ssh = FakeSSH().on("id -un", out="medic").on("whoami", out="administrator")
    ctx = _ctx(tmp_path, ssh)
    ip = ctx.intel.boxes()[0]["ip"]
    out = _run_stage(ctx, ip, "access", "full")
    assert out["ok"] is True
    assert "default credentials" in out["detail"]
    probes = [c for c in ssh.calls if c["cmd"] in ("id -un", "whoami")]
    assert len(probes) == 1
    assert probes[0]["password"] == "boxpw-1"
    assert ctx.world.foothold(ip) is not None


def test_sweep_runs_only_when_the_default_credential_fails(tmp_path):
    ssh = FakeSSH()
    ssh.on(lambda call: call["cmd"] in ("id -un", "whoami")
           and call["password"] == "boxpw-1", rc=1,
           err="Permission denied, please try again.")
    ctx = _ctx(tmp_path, ssh)
    ip = ctx.intel.boxes()[0]["ip"]
    out = _run_stage(ctx, ip, "access", "full")
    assert "defaults:" in out["detail"]
    assert "spray:" in out["detail"]
