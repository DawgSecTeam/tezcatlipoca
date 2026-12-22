"""Phase 8: seed teams, unpause the engine, create injects (each once), then the opt-in portal."""

from config.injects_config import injects_fingerprint
from engine.engine_event_ops import ensure_event_conf_current
from portal.portal_ops import deploy_portal
from quotient.lifecycle_ops import resolve_inject_times_at, utc_now_rfc3339
from quotient.setup import (create_injects, engine_paused, seed_teams,
                            start_competition_clock, unpause_engine)
from common.ssh_ops import wait_for_http
from common.timing import timed
from deploy_lib.phases._snapshots import snap_prepared


def phase8_seed(ctx):
    if ctx.from_phase > 8:
        print("[8/8] Skipped (resume).")
        return
    held = bool(ctx.state.get("hold_start"))
    print("[8/8] Seeding competition and creating injects...")

    with timed(ctx.comp_dir, 8, "wait_quotient_http"):
        if wait_for_http(f"http://{ctx.scoring_ip}/api/login", timeout=120) is False:
            raise RuntimeError(f"Quotient did not answer HTTP at {ctx.scoring_ip} within 120s")

    # Re-push event.conf if comp files changed before a resume (no-op when unchanged).
    if ctx.boxes and ctx.box_creds:
        with timed(ctx.comp_dir, 8, "event_conf_drift"):
            fresh = ensure_event_conf_current(
                ctx.comp_dir, ctx.teams, ctx.boxes, ctx.tf_ctx, ctx.name,
                admin_password=ctx.admin_password, scoring_password=ctx.scoring_password,
                inject_password=ctx.inject_password, box_creds=ctx.box_creds,
                box_password=ctx.box_password,
                extra_credlists=({"domain": ctx.domain_creds} if ctx.domain_creds else None))
        if fresh is False:
            ctx.state["event_conf_repushed"] = True
            # A rewritten event.conf invalidates the seeded flag: the next step must actually
            # seed, or the range keeps scoring the DB's old team set (F-081).
            ctx.state.pop("seeded", None)
            ctx.save_state()
            with timed(ctx.comp_dir, 8, "wait_quotient_after_repush"):
                if wait_for_http(f"http://{ctx.scoring_ip}/api/login", timeout=180) is False:
                    raise RuntimeError(
                        f"Quotient did not come back after event.conf restart at {ctx.scoring_ip}")

    quotient_ctx = {
        "teams": {team_key: team_data["identifier"] for team_key, team_data in ctx.teams.items()},
        "quotient_admin_password": ctx.admin_password,
    }

    if not ctx.state.get("seeded"):
        # Always seed with start=False BEFORE snap_prepared so tz-ready captures a stopped
        # competition clock and zero elapsed time; unpause_engine starts the clock afterwards
        # when --hold-start is not set.
        print("  Seeding teams (clock held until prepared restore point is captured)...")
        with timed(ctx.comp_dir, 8, "seed_teams"):
            seed_teams(ctx.scoring_ip, quotient_ctx, start=False)
        ctx.state["seeded"] = True
        ctx.save_state()
    else:
        print("  Teams already seeded (resume) — skipping.")

    deploy_portal(ctx)

    if not ctx.state.get("red_deployed"):
        snap_prepared(ctx)

    # Arm red BEFORE starting the scoring clock (or mark held on --hold-start) so implant
    # deployment time is never billed against teams and T0 opens on an armed range.
    from deploy_lib.phases.final import begin_red_after_delivery
    begin_red_after_delivery(ctx, ctx.state.get("red"))

    if held:
        print("  Start is HELD (--hold-start): the engine stays paused and injects are "
              "deferred — begin the competition with:")
        print(f"      python3 competition-ops.py start --comp-dir {ctx.comp_dir}")
    else:
        if not ctx.state.get("engine_unpaused"):
            if not ctx.state.get("t0"):
                # T0 is the inject anchor; save it before the clock POST so a crash between
                # the clock and the unpause cannot lose it and drift every inject window.
                ctx.state["t0"] = utc_now_rfc3339()
                ctx.save_state()
            paused = engine_paused(ctx.scoring_ip, quotient_ctx)
            if paused is False:
                print("  Engine reports itself unpaused — ensuring clock started and recording.")
                start_competition_clock(ctx.scoring_ip, quotient_ctx)
            else:
                with timed(ctx.comp_dir, 8, "unpause_engine"):
                    unpause_engine(ctx.scoring_ip, quotient_ctx)
            ctx.state["engine_unpaused"] = True
            ctx.save_state()
        else:
            if not ctx.state.get("t0"):
                # A resume of a range whose clock is already running and whose T0 predates
                # the field: the first anchor recorded is the best a re-run can reuse.
                ctx.state["t0"] = utc_now_rfc3339()
                ctx.save_state()
            print("  Engine already unpaused (resume) — skipping.")

        want_injects = injects_fingerprint(ctx.injects) if ctx.injects else None
        if ctx.injects and (not ctx.state.get("injects_created")
                            or ctx.state.get("injects_fingerprint") != want_injects):
            print(f"  Creating {len(ctx.injects)} inject(s) anchored at T0="
                  f"{ctx.state.get('t0') or 'now'}...")
            resolve_inject_times_at(ctx.injects, ctx.state.get("t0"))
            with timed(ctx.comp_dir, 8, "create_injects", f"x{len(ctx.injects)}"):
                _created, failed_titles = create_injects(ctx.scoring_ip, ctx.admin_password, ctx.injects)
            if failed_titles:
                print(f"  WARNING: {len(failed_titles)} inject(s) failed to create: "
                      f"{', '.join(failed_titles)} — re-run --from-phase 8 to retry "
                      f"(existing injects are deduped)")
            else:
                ctx.state["injects_created"] = True
                ctx.state["injects_fingerprint"] = want_injects
                ctx.save_state()
        elif ctx.injects:
            print("  Injects already created (resume) — skipping.")

