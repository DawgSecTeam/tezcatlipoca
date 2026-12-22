"""Read and push Quotient's event.conf (engine-authoritative secrets)."""

import hashlib
import json
import toml

from quotient.setup import build_event_conf
from engine.engine_cmd_ops import _run_engine_cmd, push_engine_secret


def read_event_conf(ctx):
# The engine's files are the source of truth after a re-bootstrap or a partially applied
# seed — the state document can drift. box_password is baked into the boxes and is not
# recoverable here.
    import tomllib

    def _read(path):
        return _run_engine_cmd(ctx, f"sudo cat {path}", step=f"read {path}",
                               capture=True, timeout=30).stdout

    secrets = {}
    event = tomllib.loads(_read("/opt/quotient/config/event.conf"))
    admins = event.get("admin") or []
    if admins:
        secrets["admin_password"] = admins[0].get("pw")
    team_pws = {t.get("name"): t.get("pw") for t in event.get("team") or []}
    if team_pws:
        secrets["team_passwords"] = team_pws
    injects = event.get("inject") or []
    if injects:
        secrets["inject_password"] = injects[0].get("pw")

    box_creds = {}
    for line in _read("/opt/quotient/config/credlists/linux.credlist").splitlines():
        line = line.strip()
        if line and "," in line:
            user, pw = line.split(",", 1)
            box_creds[user] = pw
    if box_creds:
        secrets["box_creds"] = box_creds

    extra = {}
    listing = _run_engine_cmd(ctx, "ls /opt/quotient/config/credlists/ 2>/dev/null || true",
                              step="list credlists", check=False, capture=True,
                              timeout=30).stdout
    for fname in listing.split():
        if fname == "linux.credlist" or not fname.endswith(".credlist"):
            continue
        pairs = {}
        for line in _read(f"/opt/quotient/config/credlists/{fname}").splitlines():
            line = line.strip()
            if line and "," in line:
                user, pw = line.split(",", 1)
                pairs[user] = pw
        if pairs:
            extra[fname[:-len(".credlist")]] = pairs
    if extra:
        secrets["extra_credlists"] = extra

    for line in _read("/opt/quotient/.env").splitlines():
        if line.startswith("POSTGRES_PASSWORD="):
            secrets["postgres_password"] = line.split("=", 1)[1]
        elif line.startswith("REDIS_PASSWORD="):
            secrets["redis_password"] = line.split("=", 1)[1]
    return secrets


def _quotient_ctx(teams, boxes, event_name, admin_password, scoring_password,
                  inject_password, platform="proxmox"):
    return {
        "teams": {team_key: team_data["identifier"] for team_key, team_data in teams.items()},
        "boxes_per_team": boxes,
        "team_passwords": {team_key: team_data["password"] for team_key, team_data in teams.items()},
        "event_name": event_name,
        "quotient_admin_password": admin_password,
        "quotient_scoring_password": scoring_password or admin_password,
        "inject_password": inject_password,
        "platform": platform or "proxmox",
    }


def _resolve_platform(comp_dir, ctx):
    if (ctx or {}).get("platform"):
        return ctx["platform"]
    from estate import state as estate_state
    return (estate_state.read_flat(comp_dir) or {}).get("platform") or "proxmox"


def _write_event_conf(ctx, event_conf_toml):
    push_engine_secret(ctx, "/opt/quotient/config/event.conf", event_conf_toml,
                       step="push event.conf")


# Compare parsed TOML and credlist hashes so resumes after box_services.json edits rewrite
# event.conf + credlists and restart only the app service (never /opt/quotient/.env).
# Returns True (current) or False (rewritten). Unreadable inputs refuse: a blind skip let a
# resumed deploy keep scoring a stale pin set / stale credlist (F-081).
def _credlist_text(pairs):
    return "".join(f"{user},{pw}\n" for user, pw in (pairs or {}).items())


def _windows_credlist_accounts(comp_dir, box_name):
    try:
        vulns = json.loads((comp_dir / "box_vulns.json").read_text())
    except (OSError, ValueError):
        vulns = {}
    accounts = {}
    for pin in vulns.get(box_name, []):
        if not isinstance(pin, dict) or pin.get("name") != "local-user-win":
            continue
        values = pin.get("vars") or {}
        user, pw = values.get("USERNAME"), values.get("PASSWORD")
        if not user or not pw:
            continue
        if "out of scope" in str(values.get("DESCRIPTION", "")).lower():
            continue
        accounts[user] = pw
    return accounts


def box_credlist_accounts(comp_dir, boxes, box_creds, box_password=None):
    """Per-box PCR lists: Linux scores with the box credlist; Windows with its local accounts."""
    out = {}
    for box in boxes or []:
        name = box.get("name")
        if not name:
            continue
        if "win" in str(box.get("template") or "").lower():
            accounts = {}
            if box_password:
                accounts["Administrator"] = box_password
            accounts.update(_windows_credlist_accounts(comp_dir, name))
        else:
            accounts = dict(box_creds or {})
        out[name] = accounts
    return out


def _read_engine_file(ctx, path, what):
    try:
        return _run_engine_cmd(ctx, f"sudo cat {path}", step=f"read {what}",
                               capture=True, timeout=30).stdout
    except Exception as e:                                       # noqa: BLE001
        raise SystemExit(
            f"  ERROR: [event.conf] the engine's {what} is unreadable ({e}) — refusing to "
            f"skip the drift check blind; fix the engine/SSH and re-run.")


def _invalidate_seeded(comp_dir):
    """The rewrite invalidated the team seeding too: a later resume must not skip it."""
    from estate import state as estate_state
    if not estate_state.state_path(comp_dir).exists():
        return
    def _clear(document):
        document.section("run").pop("seeded", None)
    estate_state.update(comp_dir, _clear)


def ensure_event_conf_current(comp_dir, teams, boxes, ctx, event_name, admin_password,
                              scoring_password=None, inject_password=None, box_creds=None,
                              extra_credlists=None, box_password=None):
    try:
        box_services = json.loads((comp_dir / "box_services.json").read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(
            f"  ERROR: [event.conf] box_services.json unreadable ({e}) — refusing to "
            f"reconcile the engine's pins from an absent pin set.")
    desired_toml = toml.dumps(build_event_conf(
        _quotient_ctx(teams, boxes, event_name, admin_password, scoring_password,
                      inject_password, platform=_resolve_platform(comp_dir, ctx)),
        box_services))
    try:
        import tomllib
        desired = tomllib.loads(desired_toml)
        live = tomllib.loads(_read_engine_file(
            ctx, "/opt/quotient/config/event.conf", "event.conf"))
        conf_drift = json.dumps(live, sort_keys=True) != json.dumps(desired, sort_keys=True)
    except SystemExit:
        raise
    except Exception as e:                                       # noqa: BLE001
        raise SystemExit(
            f"  ERROR: [event.conf] the engine's event.conf is not valid TOML ({e}) — "
            f"refusing to reconcile it blind.")
    desired = box_credlist_accounts(comp_dir, boxes, box_creds, box_password)
    desired["linux"] = box_creds or {}
    desired.update({name: pairs for name, pairs in (extra_credlists or {}).items() if pairs})
    desired_lists = {name: _credlist_text(pairs) for name, pairs in desired.items()}
    stale = []
    for name, content in desired_lists.items():
        live_content = _read_engine_file(
            ctx, f"/opt/quotient/config/credlists/{name}.credlist", f"{name}.credlist")
        if (hashlib.sha256(content.encode()).hexdigest()
                != hashlib.sha256(live_content.encode()).hexdigest()):
            stale.append(name)
    if not conf_drift and not stale:
        return True
    print("  [event.conf] DRIFT — engine copy differs from the comp's pins/credlists"
          + (f" (event.conf)" if conf_drift else "")
          + (f" (credlists: {', '.join(sorted(stale))})" if stale else "")
          + "; rewriting and restarting the scoring app (phase-3 bake predates a resumed fix)")
    if conf_drift:
        _write_event_conf(ctx, desired_toml)
    for name in stale:
        push_engine_secret(ctx, f"/opt/quotient/config/credlists/{name}.credlist",
                           desired_lists[name], step=f"push {name}.credlist")
    _invalidate_seeded(comp_dir)
    _run_engine_cmd(ctx, "cd /opt/quotient && sudo docker compose restart server",
                    timeout=300, step="restart quotient server")
    return False


def push_event_conf(comp_dir, teams, boxes, ctx, event_name, admin_password,
                    postgres_password, redis_password, box_creds, inject_password=None,
                    extra_credlists=None, scoring_password=None, box_password=None):
# Each extra credlist is pushed as <name>.credlist and must be named by some check's credlist
# override so build_event_conf declares it in CredlistSettings.

    key = ctx["ssh_key_path"]
    scoring_ip = ctx["scoring_engine_ip"]
    scoring_user = ctx["vm_username"]

    box_services = json.loads((comp_dir / "box_services.json").read_text())

    event_conf = build_event_conf(_quotient_ctx(teams, boxes, event_name, admin_password,
                                                scoring_password, inject_password,
                                                platform=_resolve_platform(comp_dir, ctx)),
                                  box_services)
    _write_event_conf(ctx, toml.dumps(event_conf))

    # Legacy alias for read_event_conf/resync; unpinned from event.conf so it has no PCR category.
    push_engine_secret(ctx, "/opt/quotient/config/credlists/linux.credlist",
                       _credlist_text(box_creds), step="push linux.credlist")
    for list_name, pairs in box_credlist_accounts(
            comp_dir, boxes, box_creds, box_password).items():
        push_engine_secret(ctx, f"/opt/quotient/config/credlists/{list_name}.credlist",
                           _credlist_text(pairs), step=f"push {list_name}.credlist")
        print(f"  Pushed credlist {list_name}.credlist ({len(pairs)} account(s))")

    for list_name, pairs in (extra_credlists or {}).items():
        push_engine_secret(ctx, f"/opt/quotient/config/credlists/{list_name}.credlist",
                           _credlist_text(pairs), step=f"push {list_name}.credlist")
        print(f"  Pushed credlist {list_name}.credlist ({len(pairs)} account(s))")

    env_content = (
        f"POSTGRES_PASSWORD={postgres_password}\n"
        "POSTGRES_USER=engineuser\n"
        "POSTGRES_HOST=db\n"
        "POSTGRES_DB=engine\n"
        f"REDIS_PASSWORD={redis_password}\n"
    )
    push_engine_secret(ctx, "/opt/quotient/.env", env_content, step="push quotient .env")

    # Restart only the app service: restarting the postgres/redis services too makes Quotient
    # come up while Postgres is still in recovery, which is the boot race the template path
    # retries. The service is `server` in quotient's compose file; `quotient` is only the
    # container-name prefix, so naming it here made compose exit 1 with "no such service".
    _run_engine_cmd(ctx, "cd /opt/quotient && sudo docker compose restart server",
                    # A container restart can run past a minute on a loaded node.
                    timeout=300, step="restart quotient server")

    print("  Event configuration pushed to scoring engine")
