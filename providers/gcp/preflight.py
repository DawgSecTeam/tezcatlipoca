"""GCP preflight: every refusal that runs before any cloud mutation.

Order mirrors the proxmox gates: the platform matrix (lineups gcp cannot host yet
refuse at submit time, not mid-deploy), image-map resolution for every box type and
both engine/red01 bases, the leftover-range label sweep, the engine NIC ceiling,
quota headroom, and the headscale contract.
"""

from providers.gcp import compute
from providers.gcp.naming import LABEL_COMP, LABEL_ROLE, LABEL_RUN
from providers.gcp.client import gapi


def run_capacity_preflight(ctx, comp_dir, from_phase):
    if from_phase <= 2:
        from infra.gates import catalog_gate
        creds = compute.session()
        _matrix_gate(ctx)
        _image_map_gate(creds, ctx)
        _leftover_gate(creds, ctx)
        _nic_gate(ctx)
        _quota_gate(creds, ctx)
        _headscale_gate(ctx)
        catalog_gate(comp_dir)


def _matrix_gate(ctx):
    problems = []
    for box in ctx.boxes:
        if box.get("in_path"):
            problems.append(
                f"{box['name']}: in-path firewalls need the appliance image tier, which "
                f"gcp does not have yet (VyOS-on-GCP is the pending work; pfSense cannot "
                f"run on GCP at all)")
        if box.get("unmanaged"):
            problems.append(f"{box['name']}: unmanaged appliance boxes have no gcp path")
        if int(box.get("last_octet") or 0) >= 253:
            problems.append(
                f"{box['name']}: last_octet {box['last_octet']} shifts to "
                f".{int(box['last_octet']) + 1} on gcp, which GCE reserves (.254/.255)")
    # Windows boxes: the boot-time channel IS implemented (windows_startup_script bakes
    # the proxmox bootstrap contract into windows-startup-script-ps1 metadata; the gcp
    # guest environment runs it as SYSTEM at first boot) — a stale refusal here used to
    # block any Windows lineup before that channel could prove itself.
    if problems:
        raise SystemExit(
            "  ERROR: this lineup is not deployable on the gcp platform:\n      - "
            + "\n      - ".join(problems)
            + "\n      Deploy it on proxmox, or trim the boxes. The matrix grows as the "
              "gcp workstreams land.")


def _image_map_gate(creds, ctx):
    from providers.gcp import image_ops
    wanted = {box["template"] for box in ctx.boxes} | {"engine-base", "red01-base"}
    missing = []
    for template in sorted(wanted):
        try:
            image_ops.resolve_base(creds, template)
        except SystemExit as e:
            missing.append(str(e).strip())
    if missing:
        raise SystemExit("\n".join(missing))


def _leftover_gate(creds, ctx):
    """A range of this competition already standing is a refusal, never reaped — EXCEPT
    this run's own interrupted attempt (same comp, same run id), which phase 1 reclaims
    the way the proxmox flow reclaims its interrupted clones: a comp dir keeps one run
    id, so tz-run == ours is a crash leftover, not a live concurrent range."""
    from common.constants import GOLDEN_TAG, comp_slug
    from providers.gcp import naming
    slug = comp_slug(ctx.comp_name)
    # The gates run BEFORE the secrets mint mints/reuses the run id, so the identity comes
    # from the same source the mint reads: the state document's persisted run id.
    mine_hex = naming.run_hex((ctx.previous_state or {}).get("run_id")
                              or getattr(ctx, "run_id", ""))
    others, ours, kept = [], [], []
    live_instances = compute.instances(creds, [(LABEL_COMP, slug)])
    live_runs = {(i.get("labels") or {}).get(LABEL_RUN) for i in live_instances}
    for info in live_instances:
        run = (info.get("labels") or {}).get(LABEL_RUN) or "?"
        (ours if run == mine_hex else others).append(f"instance {info['name']} (run {run})")
    for info in (gapi(creds, "GET", "global/images",
                     params={"filter": f"labels.{LABEL_COMP}={slug}",
                             "maxResults": 500}).get("items") or []):
        labels = info.get("labels") or {}
        run = labels.get(LABEL_RUN) or "?"
        role = labels.get(LABEL_ROLE) or ""
        if run == mine_hex:
            ours.append(f"image {info['name']} (run {run})")
        elif role in (GOLDEN_TAG, "engine-template") and run not in live_runs:
            kept.append(f"image {info['name']} (run {run})")
        else:
            others.append(f"image {info['name']} (run {run})")
    if others:
        raise SystemExit(
            f"  ERROR: this competition already has a gcp range standing (another run):\n      - "
            + "\n      - ".join(others)
            + "\n      A deploy never destroys a leftover range. Reclaim it with "
              f"destroy-competition.py (--comp-dir {ctx.comp_dir}), or resume the run "
              f"that owns it.")
    if kept:
        print(f"  Preflight: {len(kept)} kept template image(s) from a prior --teams-only "
              f"run available for hash-verified adoption")
    if ours:
        print(f"  Preflight: {len(ours)} interrupted piece(s) of THIS run standing — "
              f"phase 1 reclaims them")
    return ours


def _nic_gate(ctx):
    from deploy_lib.phases._estate import has_in_path_firewall, slot_team_identifiers
    from common.utils import stages_red
    from estate import config
    teams = slot_team_identifiers(ctx)
    nics = 1 + len(teams) + (len(teams) if has_in_path_firewall(ctx) else 0) \
        + (1 if stages_red(ctx.comp_dir) else 0)
    # The machineTypes API does not expose per-family NIC limits, so the configured
    # ceiling is what preflight trusts; the create call refuses past the real one.
    ceiling = int(config.active().get("gcp.max_engine_nics") or 8)
    if nics > ceiling:
        raise SystemExit(
            f"  ERROR: the engine needs {nics} network interfaces (mgmt + {len(teams)} "
            f"teams + red), but the gcp ceiling is {ceiling} (gcp.max_engine_nics). "
            f"Raise the config value for a NIC-dense family, or shrink the range.")
    return nics


def _quota_gate(creds, ctx):
    from common.utils import stages_red
    region = compute.region()
    region_quota = {q["metric"]: q for q in gapi(creds, "GET", f"regions/{region}")["quotas"]}
    global_quota = {q["metric"]: q for q in gapi(creds, "GET", "")["quotas"]}

    teams = len(ctx.teams)
    goldens = len(ctx.boxes)
    # The transient engine-template build VM is counted too: the bake holds its
    # 4 CPUs / 40 GB / ephemeral address while the engine and red01 stand.
    cpus = sum(box["cpu"] for box in ctx.boxes) * teams \
        + (goldens + 3 + (1 if stages_red(ctx.comp_dir) else 0)) * 4
    disk_gb = sum(box.get("disk_gb") or 10 for box in ctx.boxes) * teams \
        + sum(box.get("disk_gb") or 10 for box in ctx.boxes) + 40 * (goldens + 3)
    machine_images = (2 * len(ctx.all_targets)          # tz-base + tz-ready per box
                      + goldens                          # golden build pre-plant marks
                      + 2)                               # seed slack
    # Every instance here is e2-custom (instance_ops.machine_type), so E2_CPUS — the FAMILY
    # quota — is what create actually bills against; the regional CPUS gate alone let a
    # range pass preflight and then die at the first create. Peak concurrency: the team set
    # beside the 4-vCPU engine and 4-vCPU red01; goldens bake one at a time beside the
    # engine, and a resumed engine-template bake adds one 4-vCPU build VM.
    peak_cpus = 4 + sum(box["cpu"] for box in ctx.boxes) * teams \
        + (4 if stages_red(ctx.comp_dir) else 0)
    peak_cpus = max(peak_cpus, 4 + max([4, *(box["cpu"] for box in ctx.boxes)]))
    checks = (
        (region_quota, "CPUS", cpus),
        (region_quota, "E2_CPUS", peak_cpus),
        (region_quota, "DISKS_TOTAL_GB", disk_gb),
        (region_quota, "IN_USE_ADDRESSES", 3),          # engine + red01 + the build VM
        (global_quota, "NETWORKS", 1),                   # the per-run VPC
        (global_quota, "MACHINE_IMAGES", machine_images),
        (global_quota, "IMAGES", goldens + 2),           # goldens + engine template + slack
    )
    problems = []
    for table, metric, needed in checks:
        entry = table.get(metric)
        if not entry:
            continue
        free = entry["limit"] - entry["usage"]
        if needed > free:
            problems.append(f"{metric}: this range needs ~{needed}, the project has "
                            f"{free:.0f} free (limit {entry['limit']:.0f}, usage "
                            f"{entry['usage']:.0f})")
    if problems:
        raise SystemExit(
            "  ERROR: the gcp project's quotas cannot hold this range:\n      - "
            + "\n      - ".join(problems)
            + "\n      Raise the quota in the GCP console, shrink the range (--teams), "
              "or reclaim ranges you no longer need.")
    print("  Preflight: gcp quotas ok")


def _headscale_gate(ctx):
    """Same contract as the proxmox gate: remote access ships with every deploy."""
    from common.utils import compfile_flag
    import subprocess
    if not compfile_flag(ctx.comp_dir / "Compfile", "remote_access", 1):
        return
    from net import remote_access_ops
    remote_access_ops._headscale_env()  # SystemExit naming the missing vars
    try:
        reachable = remote_access_ops.hs_cli("health", timeout=30,
                                             check=False).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        reachable = False
    if not reachable:
        raise SystemExit(
            "  ERROR: headscale is unreachable — remote access ships with every deploy, "
            "so the headscale host must be reachable before the gcp preflight passes. "
            "Fix TEZ_HEADSCALE_* in .env, or set `remote_access 0` in the Compfile.")
