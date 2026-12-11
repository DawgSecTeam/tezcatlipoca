"""GCP preflight: every refusal that runs before any cloud mutation.

Order mirrors the proxmox gates: the platform matrix (lineups gcp cannot host yet
refuse at submit time, not mid-deploy), image-map resolution for every box type and
both engine/red01 bases, the leftover-range label sweep, the engine NIC ceiling,
quota headroom, and the headscale contract.
"""

from providers.gcp import compute, instance_ops, network_ops
from providers.gcp.naming import LABEL_ROLE, LABEL_RUN
from providers.gcp.client import gapi


def run_capacity_preflight(ctx, comp_dir, from_phase):
    if from_phase <= 2:
        from infra.gates import catalog_gate
        creds = compute.session()
        _matrix_gate(ctx)
        _image_map_gate(creds, ctx)
        _leftover_gate(creds, ctx, from_phase)
        _nic_gate(ctx)
        _quota_gate(creds, ctx)
        network_ops._ops_sources()
        _headscale_gate(ctx)
        catalog_gate(comp_dir)


def _matrix_gate(ctx):
    from portal.portal_ops import portal_enabled
    problems = []
    if getattr(ctx, "comp_dir", None) and portal_enabled(ctx.comp_dir):
        problems.append(
            "portal is enabled, but the workshop portal has no gcp path yet "
            "(disable portal in the Compfile or deploy on proxmox)")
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
    if problems:
        raise SystemExit(
            "  ERROR: this lineup is not deployable on the gcp platform:\n      - "
            + "\n      - ".join(problems)
            + "\n      Deploy it on proxmox, or trim the boxes. The matrix grows as the "
              "gcp workstreams land.")


def _image_map_gate(creds, ctx):
    from providers.gcp import image_ops
    from common.windows_ops import is_windows_template
    from estate import config
    wanted = {box["template"] for box in ctx.boxes} | {"engine-base", "red01-base"}
    missing = []
    sa = config.active().gcp.windows_service_account
    if sa and any(is_windows_template(box["template"]) for box in ctx.boxes):
        scopes = instance_ops.guest_scopes()
        if sa == compute.default_service_account(creds):
            missing.append(
                "  ERROR: gcp.windows_service_account is the project's default service "
                "account. Give the Windows guests their own identity (e.g. "
                "windows-guest@<project>.iam.gserviceaccount.com) that holds NO project "
                "IAM role — at most roles/logging.logWriter — because the guest is "
                "deliberately vulnerable and any role on that SA is reachable from it.")
        if any(not scope.startswith("https://") for scope in scopes):
            missing.append(
                "  ERROR: gcp.windows_service_account_scopes must be a comma list of "
                "OAuth scope URLs")
        if instance_ops.CLOUD_PLATFORM_SCOPE in scopes:
            print("  WARNING: gcp.windows_service_account_scopes grants the MAXIMAL "
                  "cloud-platform OAuth scope to the Windows guest service account. "
                  "A participant on a compromised box can mint that token; keep the SA's "
                  "IAM to no role or roles/logging.logWriter, or drop the scope.")
    for template in sorted(wanted):
        try:
            image_ops.resolve_base(creds, template)
        except SystemExit as e:
            missing.append(str(e).strip())
    if missing:
        raise SystemExit("\n".join(missing))


def _leftover_gate(creds, ctx, from_phase=1):
    """Refuse live range replacement and names occupied by resources without ownership."""
    from common.constants import GOLDEN_TAG
    from providers.gcp import naming
    # The gates run BEFORE the secrets mint mints/reuses the run id, so the identity comes
    # from the same source the mint reads: the state document's persisted run id.
    run_id = (ctx.previous_state or {}).get("run_id") or getattr(ctx, "run_id", "")
    mine_hex = naming.run_hex(run_id)
    my_prefix = naming.prefix(ctx.comp_name, run_id) if mine_hex else ""
    collisions, ours, kept = [], [], []
    live_instances = compute.instances(creds)
    live_runs = {(i.get("labels") or {}).get(LABEL_RUN) for i in live_instances
                 if naming.unproven(i, ctx.comp_name)}
    for info in live_instances:
        run = (info.get("labels") or {}).get(LABEL_RUN) or ""
        if mine_hex and naming.owned(info, ctx.comp_name, run_id):
            if from_phase == 1 and (info.get("labels") or {}).get(LABEL_ROLE) not in naming.BUILD_ROLES:
                collisions.append(f"live instance {info['name']} (resume or explicitly destroy this range)")
                continue
            ours.append(f"instance {info['name']} (run {run})")
        elif ((not run and naming.unproven(info, ctx.comp_name))
              or (my_prefix and str(info.get("name") or "").startswith(f"{my_prefix}-"))):
            collisions.append(f"instance {info['name']} (run {run or '?'})")
    for info in compute.images(creds):
        labels = info.get("labels") or {}
        run = labels.get(LABEL_RUN) or ""
        role = labels.get(LABEL_ROLE) or ""
        if mine_hex and naming.owned(info, ctx.comp_name, run_id):
            ours.append(f"image {info['name']} (run {run})")
        elif ((not run and naming.unproven(info, ctx.comp_name))
              or (my_prefix and str(info.get("name") or "").startswith(f"{my_prefix}-"))):
            collisions.append(f"image {info['name']} (run {run or '?'})")
        elif (role in (GOLDEN_TAG, "engine-template") and run not in live_runs
              and naming.owned(info, ctx.comp_name, run)):
            kept.append(f"image {info['name']} (run {run})")
    if collisions:
        raise SystemExit(
            f"  ERROR: this competition has a colliding gcp resource standing:\n      - "
            + "\n      - ".join(collisions)
            + "\n      A deploy never destroys a colliding resource. Reclaim it with "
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
    from common.targets import has_in_path_firewall, slot_team_identifiers
    from common.utils import stages_red
    from estate import config
    teams = slot_team_identifiers(ctx)
    nics = 1 + len(teams) + (len(teams) if has_in_path_firewall(ctx) else 0) \
        + (1 if stages_red(ctx.comp_dir) else 0)
    ceiling = min(4, int(config.active().get("gcp.max_engine_nics") or 4))
    if nics > ceiling:
        raise SystemExit(
            f"  ERROR: the engine needs {nics} network interfaces (mgmt + {len(teams)} "
            f"teams + red), but the gcp ceiling is {ceiling} (gcp.max_engine_nics). "
            f"The four-vCPU engine supports at most four vNICs.")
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
    machine_images = (2 * teams * goldens               # tz-base + tz-ready per box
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
