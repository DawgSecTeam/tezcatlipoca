import hashlib
import json

from golden.golden_target_ops import _template_vmid_map, template_vmid, unbooted_golden_boxes
from nakonops.nakon_bundle_ops import build_nakon_bundle
from nakonops.nakon_config_ops import generate_nakon_config, generate_stage_configs
from engine.template_freeze import frozen_code_drift, frozen_state, golden_freeze_gate

from deploy_lib.golden_plan import golden_hash_entries
from estate import config


def generate_stage_configs_and_hashes(ctx, comp_dir):
# Golden hashes and the config-class frozen gate are computed BEFORE phase 1 (phase 4's rebuild gate and the estate apply consume them); the frozen gate fires here so a freeze refuses before any Proxmox mutation.
    ctx.nakon_config_path = generate_nakon_config(ctx.teams, ctx.boxes, ctx.difficulty, comp_dir, ctx.box_password,
                                               box_username=ctx.box_username, platform=ctx.platform)
    ctx.unbooted = unbooted_golden_boxes(comp_dir)
    (ctx.golden_config_path, ctx.predomain_config_path, ctx.final_config_path,
     _postclone_path, ctx.late_config_path) = generate_stage_configs(
        comp_dir, ctx.teams, ctx.boxes, unbooted=ctx.unbooted)

    golden_bundle = build_nakon_bundle(ctx.golden_config_path)
    golden_machines_by_box = {
        m["name"].rsplit("-golden", 1)[0]: m
        for m in json.loads(ctx.golden_config_path.read_text())["machines"]
    }
    base_template_ids = {}
    if getattr(ctx, "platform", "") == "gcp":
        from providers.gcp import compute, image_ops
        creds = compute.session()
        for template in {box["template"] for box in ctx.boxes}:
            base = image_ops.resolve_base(creds, template)
            base_template_ids[template] = int.from_bytes(
                hashlib.sha256(base.encode()).digest()[:8], "big")
    else:
        template_nodes = {config.active().proxmox.node}
        if ctx.placement:
            template_nodes = {ctx.placement["nodes"][name]["node"]
                              for name in ctx.placement["team_nodes"].values()}
        maps = {name: _template_vmid_map(name) for name in sorted(template_nodes)}
        for template in {box["template"] for box in ctx.boxes}:
            ids = {host: template_vmid(inventory, template) for host, inventory in maps.items()}
            if len(ids) == 1:
                base_template_ids[template] = next(iter(ids.values()))
            elif ids:
                base_template_ids[template] = ids
    ctx.golden_inputs, ctx.golden_hashes = golden_hash_entries(
        ctx.boxes, base_template_ids, golden_machines_by_box, golden_bundle,
        ctx.box_password, ctx.box_username, config.active().ssh.public_key,
        ctx.apt_cache, unbooted=ctx.unbooted)

    frozen = frozen_state(comp_dir)
    if frozen:
        # The frozen record's code verdict is warn-only (the drift gate keys on input hashes), so a commit after --freeze would run silently on unverified code — warn once here.
        code_warning = frozen_code_drift(frozen)
        if code_warning:
            print(code_warning)
        frozen_hashes = (frozen.get("hashes") or {})
        for box_name in ctx.golden_hashes:
            stored_inputs = (frozen_hashes.get("golden") or {}).get(box_name, {}).get("inputs") or {}
            golden_freeze_gate(box_name, stored_inputs, ctx.golden_inputs[box_name],
                               frozen.get("frozen_at"))
