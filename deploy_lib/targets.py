import providers

from common.targets import enumerate_targets, persist_targets
from common.utils import is_unmanaged
from common.windows_ops import is_windows_template
from estate import config


def enumerate_deploy_targets(ctx, comp_dir):
    if ctx.platform == providers.GCP:
        ctx.node = config.active().gcp.zone
    else:
        ctx.node = config.active().proxmox.node
    ctx.all_targets = enumerate_targets(ctx.teams, ctx.boxes, placement=ctx.placement,
                                        default_node=ctx.node, platform=ctx.platform)
    persist_targets(comp_dir, ctx.all_targets, ctx.boxes)
    ctx.managed_targets = [t for t in ctx.all_targets if not is_unmanaged(t["box"])]
    ctx.linux_targets = [t for t in ctx.managed_targets if not is_windows_template(t["box"]["template"])]
    ctx.windows_targets = [t for t in ctx.managed_targets if is_windows_template(t["box"]["template"])]
