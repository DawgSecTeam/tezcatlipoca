"""Between-phase engine-context read, and the end-of-deploy credentials/summary output."""

import os
import time
from pathlib import Path

from config.config_ops import write_text_atomic
from common.timing import print_timing_summary
from deploy_lib.phases._estate import engine_context


def connect_estate(ctx):
    # Between phases 2 and 3, outside every from_phase guard: a --from-phase 3+ resume never creates
    # the engine. The sequencer leaves current_phase unset here so a failure reports the requested phase.
    if not ctx.tf_ctx:
        ctx.tf_ctx = engine_context(ctx)
    ctx.ssh_key = Path(ctx.tf_ctx["ssh_key_path"])
    ctx.scoring_user = ctx.tf_ctx["vm_username"]
    ctx.scoring_ip = ctx.tf_ctx["scoring_engine_ip"]


def format_credentials_text(*, name, scoring_ip, admin_password, scoring_password=None,
                            inject_password=None, teams=None, box_username="ubuntu",
                            box_password="", box_creds=None, domain_creds=None,
                            portal_up=False, portal_url="", packet_pw=False):
    cred_lines = [
        f"# Credentials for {name} — generated {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Scoreboard:  http://{scoring_ip}",
        f"admin  {admin_password}",
    ]
    if portal_up:
        cred_lines.append(f"Portal:  {portal_url}  (team + admin logins "
                          "above; team consoles open when an admin opens access)")
    if scoring_password:
        cred_lines.append("# automation account: a SECOND admin for scheduled logins "
                          "(round-loop watchdog, unattended verify) — least privilege "
                          "and a separate audit trail")
        cred_lines.append(f"scoring  {scoring_password}")
    if packet_pw:
        cred_lines.append("# box credentials below are the packet-published defaults "
                          "(passwords.json) — teams rotate them at minute zero")
    if inject_password:
        cred_lines.append(f"inject  {inject_password}")
    for team_name, team_data in (teams or {}).items():
        cred_lines.append(f"{team_name}  {team_data['password']}  (192.168.{team_data['identifier']}.0/24)")
    cred_lines.append(f"box-login ({box_username})  {box_password}")
    for user, pw in (box_creds or {}).items():
        cred_lines.append(f"box-credlist-{user}  {pw}")
    for user, pw in (domain_creds or {}).items():
        cred_lines.append(f"box-credlist-domain-{user}  {pw}")
    return "\n".join(cred_lines) + "\n"


def write_credentials_file(ctx):
    portal = ctx.state
    text = format_credentials_text(
        name=ctx.name, scoring_ip=ctx.scoring_ip, admin_password=ctx.admin_password,
        scoring_password=ctx.scoring_password, inject_password=ctx.inject_password,
        teams=ctx.teams, box_username=ctx.box_username, box_password=ctx.box_password,
        box_creds=ctx.box_creds, domain_creds=ctx.domain_creds,
        portal_up=bool(portal.get("portal_up")), portal_url=portal.get("portal_url") or "",
        packet_pw=bool(ctx.packet_pw))
    cred_path = ctx.comp_dir / "credentials.txt"
    # operator/packet-facing file: 0600 at creation, same rule as teams.json and the state document
    write_text_atomic(cred_path, text)


def print_live_summary(ctx):
    # the only place the generated secrets are printed
    # The dashboard persists this stdout to run.log and serves it; TEZ_REDACT_CONSOLE makes it
    # keep the operator-facing banner without the credential values (F-056). credentials.txt
    # remains the 0600 place an operator reads them from.
    redact = bool(os.environ.get("TEZ_REDACT_CONSOLE"))

    def secret(value):
        return "<redacted>" if redact else value

    print(f"\n{'='*60}")
    print(f"  {ctx.name} is live")
    print(f"{'='*60}")
    print(f"Scenario: {ctx.scenario}")
    print(f"Saved to: competitions/{ctx.comp_name}/  (credentials.txt, mode 0600)")
    print(f"\nScoreboard:    http://{ctx.scoring_ip}")
    if ctx.state.get("hold_start"):
        print("START HELD:    the competition is NOT started — begin it with")
        print(f"               python3 competition-ops.py start --comp-dir {ctx.comp_dir}")
    portal = ctx.state
    if portal.get("portal_up"):
        print(f"Portal:        {portal.get('portal_url')}")
    print(f"Admin login:   admin / {secret(ctx.admin_password)}")
    if ctx.scoring_password:
        print(f"Scoring login: scoring / {secret(ctx.scoring_password)}   (automation; "
              f"separate session from admin)")
    if ctx.inject_password:
        # the count is local either way; "loaded" was a claim about the engine the deploy never
        # checked, and on a held start it was false — seed.py defers create_injects to `start`
        print(f"Inject login:  inject / {secret(ctx.inject_password)}   ({len(ctx.injects)} "
              f"inject(s) {'created at start' if ctx.state.get('hold_start') else 'loaded'})")
    print("\nTeam logins:")
    for team_name, team_data in ctx.teams.items():
        print(f"  {team_name} / {secret(team_data['password'])}  "
              f"(subnet 192.168.{team_data['identifier']}.0/24)")
    print(f"\nBox login:     {ctx.box_username} / {secret(ctx.box_password)}  (every team box)")
    print("Box credlist:  " + ", ".join(f"{u}/{secret(p)}" for u, p in ctx.box_creds.items()))
    print(f"\nScoring engine SSH: ssh -i {ctx.ssh_key} {ctx.scoring_user}@{ctx.scoring_ip}")
    print(f"{'='*60}")


def finish_deploy(ctx):
    # the last thing deploy() does
    # The slots are real VMs from here on, so the collision gate covers them by itself.
    from infra import reservations
    reservations.release(ctx.comp_dir)
    write_credentials_file(ctx)
    print_timing_summary(ctx.comp_dir)
    print_live_summary(ctx)
