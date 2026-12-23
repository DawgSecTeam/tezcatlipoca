import sys

from config.comp_validation import validate_comp_dir
from config.config_ops import load_boxes, load_packet_passwords
from config.injects_config import load_injects
from common.constants import SCORING_ENGINE_VMID
from common.utils import compfile_flag, competition_name, load_compfile, load_users_config
from estate import config
from estate import state as estate_state


def resolve_engine_vmid(ctx, comp_dir, from_phase, scoring_vmid):
    if from_phase > 1:
        try:
            ctx.engine_vmid = int(estate_state.load_flat(comp_dir).get(
                "scoring_vm_id", SCORING_ENGINE_VMID))
        except (TypeError, ValueError):
            ctx.engine_vmid = SCORING_ENGINE_VMID
    else:
        if scoring_vmid is not None:
            ctx.engine_vmid = int(scoring_vmid)
        else:
            ctx.engine_vmid = int(config.active().knobs.scoring_vmid
                                  or SCORING_ENGINE_VMID)


def load_competition_spec(ctx, comp_dir):
    ctx.name, ctx.scenario, ctx.difficulty = load_compfile(comp_dir / "Compfile")
    ctx.box_username, ctx.credlist_usernames = load_users_config(comp_dir)
    ctx.nakon_jobs = max(1, compfile_flag(comp_dir / "Compfile", "nakon_jobs", 4))
    ctx.apt_cache = bool(compfile_flag(comp_dir / "Compfile", "apt_cache", 1))
    ctx.comp_name = competition_name(comp_dir)
    print(f"\n{'='*60}")
    print(f"  Deploying {ctx.comp_name}")
    print(f"{'='*60}\n")

    ctx.boxes = load_boxes(comp_dir)
    if not ctx.boxes:
        print("  ERROR: No boxes.json found. Create a new competition or add boxes.json.")
        sys.exit(1)
    # Competition-authored inputs are validated as one boundary before any phase touches the estate (a value here becomes shell text, a guest IP, or a marker path downstream).
    validate_comp_dir(comp_dir, ctx.boxes)


def load_prior_deploy_state(ctx, comp_dir, from_phase):
    # Corrupt state raises from EstateState.load (never silently reset); content gates run in check_resume_gates.
    ctx.state_path = estate_state.state_path(comp_dir)
    ctx.previous_state = estate_state.load_flat(comp_dir)
    ctx.resuming = from_phase > 1


def load_competition_inputs(ctx, comp_dir):
    ctx.injects = load_injects(comp_dir)
    ctx.packet_pw = load_packet_passwords(comp_dir)
    if ctx.packet_pw is None:
        import json
        from config.packet_ops import missing_packet_secret_files
        _, pending = missing_packet_secret_files(comp_dir)
        if "passwords.json" in pending:
            ctx.packet_pw = json.loads(pending["passwords.json"])
    ctx.packet_credlists = (ctx.packet_pw or {}).get("credlists") or {}
