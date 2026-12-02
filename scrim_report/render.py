import time
from collections import Counter
from pathlib import Path

from scrim_report import blue_side
from scrim_report import gate_table
from scrim_report import host_labels
from scrim_report import loaders
from scrim_report import red_side
from scrim_report import timefmt


# A snapshot series must see the event from its start; one that begins long after T0 cannot
# judge restorations at all (run-14f621e3 started at T+139).
SNAPSHOT_GRACE_S = 60


def injects_due(final, t0, duration_min):
    opens = []
    for inj in (final or {}).get("injects") or []:
        try:
            opens.append(timefmt.parse_ts(inj.get("OpenTime") or ""))
        except ValueError:            # a capture without the window cannot be judged
            continue
    opens.sort()
    if not opens:
        return None
    end = (t0 if t0 is not None else opens[0]) + duration_min * 60
    return sum(1 for o in opens if o <= end)


def build_report(run_dir):
    events, t0 = loaders.load_red_events(run_dir)
    world = loaders.load_world(run_dir)
    snaps = loaders.load_scoreboard(run_dir)
    labels = host_labels.box_labels(run_dir)
    teams = host_labels.load_teams(run_dir)
    host_labels.TEAM_IDENTIFIERS.update(teams)
    rm = red_side.red_metrics(events, t0, world, labels, host_labels.windows_octets(run_dir),
                              teams=teams)
    down = blue_side.down_windows(snaps)
    bm = blue_side.blue_metrics(run_dir)

    # No T0 means no event: the harness's phase list has no `event` entry, so red and blue
    # never shared a clock. The report still renders (a crash here would hide the stall and
    # pressure numbers the gates doc asks for), but nothing is scored — see the verdict.
    no_event = t0 is None
    run_meta = loaders.load_run(run_dir)
    duration_min = float(run_meta.get("duration_min") or 0)
    cal = gate_table.calibrate(duration_min, None, teams=len(teams) or 1)
    no_scoreboard = not snaps
    # A snapshot series that starts long after T0 cannot see the first kill or the first
    # restore: run-14f621e3's began at T+139, hiding a T+0 kill and a T+113 restore, and the
    # run was scored "parallel monologues" with interaction 0 while red logged one restore.
    t0_plus_first = snaps[0][0] if snaps else None
    coverage_bad = bool(snaps) and t0_plus_first is not None and t0_plus_first > SNAPSHOT_GRACE_S
    if down:
        restorations = sum(d["restorations"] for d in down.values())
        ttrs = [t for d in down.values() for t in d["ttrs_min"]]
        fast = sum(1 for t in ttrs if t <= gate_table.RESTORE_TTR_GATE_MIN)
        # per-team down-minutes are rendered straight from `down` below; a local copy was
        # built here and never used (a harness audit finding).
        max_sim = max((d["max_simultaneous_down"] for d in down.values()), default=0)
    else:
        restorations, ttrs, fast = rm["restore_reactions"], [], 0
        max_sim = None
    empty_room = (bm["cycles_rc0"] == 0 and restorations == 0
                  and rm["blue_restore_events"] == 0)
    evictions = rm["evictions"]   # only red's own health checks count; blue prose is not evidence
    # A restore-reaction is any takedown inside the window after a restore (see
    # blue_side.reactions_after_restores for why the same-service rule never fires).
    answered = blue_side.reactions_after_restores(down, rm["timeline"])
    reactions = max(rm["restore_reactions"], answered)
    # Tactics that cannot change a scored service are attempts, not breadth: `escalate`
    # self-documents as "changes no file", and rotate_credlist/lockout only count when they
    # moved a pin (which the takedown timeline already books).
    UNSCORED_TACTICS = {"escalate", "rotate_credlist", "lockout"}
    scored_tactics = [t for t in rm["distinct_tactics"] if t not in UNSCORED_TACTICS]
    unattributed = blue_side.pins_down_without_a_takedown(down, rm["timeline"])
    score = (restorations + reactions + evictions + bm["injects"] + bm["eradication"])
    # Per-run gate calibration:
    # - max_simultaneous_down judges against red's own max_concurrent_down_end pacing
    #   cap (run.json pacing), further capped at the scored services the comp lets
    #   red take down: SSH is red's access path, so a 5-service comp with two SSH
    #   pins can never reach a hardcoded 4 (live run-0637d642: 3 of 3 downable).
    # - the injects gate drops out (n/a, comp shape) when the capture proves the comp
    #   published none, and caps at the published count otherwise — a comp that
    #   shipped no injects/ dir made blue fail a gate it could never pass.
    pacing = loaders.load_pacing(run_dir)
    max_sim_threshold = int(pacing.get("max_concurrent_down_end") or 4)
    final = loaders.load_final_scoreboard(run_dir)
    incomplete = sorted((final or {}).get("capture_incomplete") or [])
    downable = [sum(1 for r in rows if not red_side.is_access_service(r.get("service")))
                for rows in ((final or {}).get("services") or {}).values() if rows]
    if downable:
        max_sim_threshold = min(max_sim_threshold, max(downable))
    # One successful takedown per service red may legally stop is the ceiling a small
    # lineup can reach; the old constant 6 was only passable through re-kills (which
    # need blue to restore first). Cap at the static gate so a big comp still asks
    # for the same sustained pressure.
    takedowns_threshold = (min(gate_table.TAKEDOWNS_GATE, sum(downable))
                           if downable else gate_table.TAKEDOWNS_GATE)
    # Balance: the least-pressured team must still feel half a fair split of the pressure
    # red actually applied, so a one-team sweep can't ride the aggregate takedowns gate to
    # PASS while another team sits untouched (run-84c0e45d: 37-vs-3, aggregate gate green).
    n_teams = len(rm["takedowns_by_team"])
    balance_threshold = max(1, int(rm["takedowns"] / (2 * n_teams))) if n_teams >= 1 else 1
    injects_published = len((final or {}).get("injects") or [])
    injects_threshold = min(2, injects_published) if injects_published else None
    # An inject cannot be answered before it opens, so a run that offered one and
    # demanded two failed blue for a structural impossibility (live run-0637d642:
    # 4 published, 1 opened inside the 20-minute window, gate asked for 2).
    if injects_threshold is not None and duration_min:
        due = injects_due(final, t0, duration_min)
        if due is not None:
            injects_threshold = min(injects_threshold, due) if due else None
    windows_boxes = bool(host_labels.windows_octets(run_dir))
    cadence_gates = ("cycles_rc0", "restorations", "injects", "notebook_entries", "timeouts")
    window_short = cal["affordable"] is False
    drop = set()
    if window_short:
        # The window cannot afford two cycles, so a cadence gate is arithmetic, not coaching.
        # It becomes n/a and one explicit `window_affordable` gate fails with the numbers.
        drop.update(cadence_gates)
    if coverage_bad:
        drop.add("restorations")   # no T0 snapshot: the series cannot prove a restoration
    gate_rows = {"red": [k for k in gate_table.GATES["red"]
                         if k[0] != "windows_footholds" or windows_boxes],
                 "blue": [k for k in gate_table.GATES["blue"]
                          if (k[0] != "injects" or injects_threshold is not None)
                          and k[0] not in drop]}
    gates = gate_table.evaluate(
        {"takedowns": rm["takedowns"],
         "min_team_takedowns": rm["min_team_takedowns"],
         "restore_reactions": reactions,
         "distinct_tactics": len(scored_tactics),
         "windows_footholds": rm["windows_footholds"], "max_simultaneous_down": max_sim,
         "stalls": len(rm["stalls"]), "evictions": evictions},
        {"cycles_rc0": bm["cycles_rc0"], "restorations": restorations,
         "injects": bm["injects"], "notebook_entries": bm["notebook_entries"],
         "timeouts": bm["timeouts"]},
        thresholds={"max_simultaneous_down": max_sim_threshold,
                    "takedowns": takedowns_threshold,
                    "min_team_takedowns": balance_threshold,
                    **({"injects": injects_threshold} if injects_threshold else {})},
        gates=gate_rows)
    if injects_threshold is None:
        gates.append(("blue", "injects", "n/a (comp ships none)", "-", "n/a", ">="))
    if not windows_boxes:
        gates.append(("red", "windows_footholds", "n/a (no Windows boxes)", "-", "n/a", ">="))
    if window_short:
        for key in cadence_gates:
            if key in ("injects",) and injects_threshold is None:
                continue
            gates.append(("blue", key, f"n/a (window affords {cal['cycles']} cycle(s))",
                          "-", "n/a", ">="))
        gates.append(("blue", "window_affordable", cal["cycles"], 2, "FAIL", ">="))
    if coverage_bad:
        gates.append(("blue", "restorations", f"n/a (first snapshot T+{t0_plus_first:.0f}s)",
                      "-", "n/a", ">="))
        gates.append(("blue", "snapshot_coverage", f"T+{t0_plus_first:.0f}s",
                      f"<= T+{SNAPSHOT_GRACE_S}s", "FAIL", "<="))
    if no_event:
        gates = [(sec, key, val, thr, "n/a", op) for sec, key, val, thr, _v, op in gates]
    gates_failed = [r for r in gates if r[4] == "FAIL"]

    L = []
    name = Path(run_dir).resolve().name
    L.append(f"# INTERACTION — {name}\n")
    L.append(f"Generated {time.strftime('%Y-%m-%d %H:%M')} from "
             f"{len(events)} red events"
             + (f", {len(snaps)} scoreboard snapshots" if snaps else "") + ".\n")
    L.append("## Verdict\n")
    if incomplete:
        # The dump says the engine was unreachable at capture: a score computed from it
        # would read as a bad game, not a bad measurement.
        verdict = (f"**INCOMPLETE — engine unreachable at capture** ({', '.join(incomplete)}). "
                   f"The event ran; the final scoreboard, injects and services could not be "
                   f"read, so this file cannot judge it. Partial score would be {score}.")
        L.append(f"{verdict}\n")
        L.append(f"Captured before the failure: "
                 f"{len(events)} red events, {len(snaps)} scoreboard snapshots.\n")
        return ("\n".join(L) + "\n",
                {"score": score, "gates_failed": 0, "incomplete": incomplete,
                 "verdict": "INCOMPLETE", "no_event": False,
                 "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    if no_event:
        verdict = ("**FAILED RUN — no event (no T0 recorded).** The harness never reached its "
                   "event phase, so no window existed in which red and blue could interact. "
                   "The numbers below are context, not a score.")
    elif empty_room:
        verdict = ("**NO INTERACTION — blue never engaged** (0 successful cycles, no "
                   "restorations, no blue_restore events). Red ran against an empty room; "
                   "per the reporting rule this is not a red success, whatever the numbers say.")
    elif score == 0:
        verdict = ("**FAILED RUN — interaction score 0: parallel monologues.** "
                   "Red and blue never touched the same game. No matter how good "
                   "red's log looks, this run taught nobody anything.")
    elif window_short:
        verdict = (f"**NOT READY — window too short to grade blue** (interaction score "
                   f"{score}). {cal['note']}: the cadence gates need two cycles and this "
                   f"window affords {cal['cycles']}. Red's gates still applied.")
    elif coverage_bad:
        verdict = (f"**NOT READY — scoreboard coverage gap** (interaction score {score}). "
                   f"The first snapshot is T+{t0_plus_first:.0f}s, so restorations from T0 "
                   f"are invisible; the restoration gates are n/a rather than failed.")
    elif gates_failed:
        verdict = (f"**NOT READY — interaction score {score}, "
                   f"{len(gates_failed)} gate(s) failed** (see Gates below).")
    else:
        verdict = f"**GREEN — interaction score {score}, all gates passed.**"
    L.append(f"{verdict}\n")
    L.append(f"Interaction score components: restorations {restorations}"
             + (" (inferred from re-kills; no scoreboard series)" if no_scoreboard else "")
             + f", red restore-reactions {reactions}"
             + (f" ({rm['restore_reactions']} re-kills + {answered} answered restores)"
                if answered != rm["restore_reactions"] else "")
             + f", evictions {evictions}, "
             f"injects {bm['injects']}, eradication {bm['eradication']}.\n")

    L.append("## Red\n")
    if events and not labels:
        L.append("_Note: no boxes.json could be resolved for this run dir, so host labels "
                 "below are raw addresses rather than box names (a fixed table would invent "
                 "the wrong names)._\n")
    L.append(f"- takedowns: **{rm['takedowns']}**")
    if rm["takedowns_by_team"]:
        dist = ", ".join(f"{t}: {n}" for t, n in sorted(rm["takedowns_by_team"].items()))
        L.append(f"  - per team: {dist}")
    for tp, host, svc, mode in rm["timeline"]:
        L.append(f"  - {timefmt.fmt_t(tp)} {host} {svc} ({mode})")
    # Rotation health (informational, not gated — yet): the biggest single target's
    # share of all takedowns (measured pathological skew: 20 of 22 were one service;
    # the number that justifies — and then measures — the rotation rule).
    if rm["timeline"]:
        per_host = Counter(host for _, host, _, _ in rm["timeline"])
        top_host, top_n = per_host.most_common(1)[0]
        L.append(f"- takedown spread: **{top_n / len(rm['timeline']) * 100:.0f}%** on one "
                 f"target ({top_host}, {top_n} of {len(rm['timeline'])}) — informational; "
                 f"rotation health")
    L.append(f"- distinct tactics (excl. health_check): **{len(scored_tactics)}** "
             f"({', '.join(scored_tactics) or 'none'})"
             + (f" — attempted but not scored: {', '.join(t for t in rm['distinct_tactics'] if t in UNSCORED_TACTICS)}"
                if [t for t in rm['distinct_tactics'] if t in UNSCORED_TACTICS] else ""))
    L.append(f"- initial access: **{len(rm['initial_access'])}** technique(s) "
             f"({', '.join(rm['initial_access']) or 'none'})")
    L.append(f"- targets touched: {', '.join(rm['targets']) or 'none'}")
    L.append(f"- restore-reactions (re-kill, or any takedown within 15 min of a restore): "
             f"**{reactions}**"
             + (f"; explicit blue_restore events: {rm['blue_restore_events']}"
                if rm["blue_restore_events"] else "")
             + (f" ({answered} answered a scoreboard restore)" if answered else ""))
    L.append(f"- Windows footholds: **{rm['windows_footholds']}**")
    L.append(f"- stalls >=10 min without a successful new action: **{len(rm['stalls'])}**")
    for a, b, gap in rm["stalls"]:
        L.append(f"  - {timefmt.fmt_t(a)} -> {timefmt.fmt_t(b)} ({gap:.0f} min)")
    L.append(f"- actions: {rm['actions_ok']} ok / {rm['actions_failed']} failed\n")

    L.append("## Blue interaction\n")
    L.append(f"- explicit blue_restore events seen by red: **{rm['blue_restore_events']}**")
    for tp, team, ip, detail in rm["blue_restore_list"]:
        L.append(f"  - {timefmt.fmt_t(tp)} {team} {host_labels.host_label(ip, labels)}: {detail}")
    if not rm["blue_restore_list"]:
        L.append("  (none — blue never restored while red was watching, or this run "
                 "predates blue_restore logging)")
    L.append(f"- evictions (footholds blue removed, from red's own health checks): "
             f"**{rm['evictions']}**\n")

    L.append("## Blue\n")
    L.append(f"- cycles rc=0: **{bm['cycles_rc0']}** of {bm['cycles_total']} logged"
             f" (manual rc=0: {bm['manual_rc0']}, timeouts at the cycle cap: "
             f"{bm['timeouts']}, cut by the event window: {bm.get('window_cuts', 0)})")
    if down:
        for team, d in sorted(down.items()):
            L.append(f"- {team}: restorations **{d['restorations']}**, "
                     f"down **{d['down_min']:.0f} min** total, "
                     f"max simultaneous down {d['max_simultaneous_down']}")
            for t in d["ttrs_min"]:
                L.append(f"  - time-to-restore {t:.0f} min")
        if ttrs:
            L.append(f"- time-to-restore <= {gate_table.RESTORE_TTR_GATE_MIN} min: **{fast}** of {len(ttrs)}")
    else:
        L.append("- restorations/down-minutes: **n/a** (run predates scoreboard-state.jsonl; "
                 "restoration count above is inferred from red's re-kills)")
    if bm["evictions_logged"]:
        L.append(f"- evictions logged by blue (EVICTED: lines): **{bm['evictions_logged']}**"
                 f" (red-observed foothold evictions: {rm['evictions']})")
    L.append(f"- injects submitted: **{bm['injects']}**")
    L.append(f"- notebook liveliness: **{bm['notebook_entries']}** entries\n")

    if final:
        L.append("## Final scores (evidence dump at capture, before teardown)\n")
        for team, rows in sorted((final.get("services") or {}).items()):
            if rows is None:
                L.append(f"- {team}: capture failed")
                continue
            downs = [r["service"] for r in rows if not r.get("up")]
            L.append(f"- {team}: {len(rows) - len(downs)} up / {len(downs)} down"
                     + (f" — down: {', '.join(downs)}" if downs else ""))
        injects = final.get("injects") or []
        subs = sum(1 for inj in injects for s in (inj.get("Submissions") or []))
        L.append(f"- injects at capture: {len(injects)} published, {subs} submissions\n")

    alerts = loaders.load_alerts(run_dir)
    if alerts:
        L.append("## Run alerts (evidence/alerts.jsonl)\n")
        for a in alerts:
            L.append(f"- {a.get('ts', '?')} **{a.get('kind', '?')}** — {a.get('detail', '')}")
        L.append("")
    elif (Path(run_dir) / "evidence").is_dir():
        L.append("## Run alerts\n")
        L.append("- none\n")

    L.append("## Calibration\n")
    L.append(f"- window: {cal['note'] or 'unknown'}"
             + (f" — affords **{cal['cycles']}** cycle(s) per lane"
                if cal["cycles"] is not None else ""))
    if window_short:
        L.append(f"- **window_affordable: FAIL** — the cadence gates need two cycles and "
                 f"this window affords {cal['cycles']}; they are reported n/a, not failed.")
    if coverage_bad:
        L.append(f"- **snapshot_coverage: FAIL** — the first scoreboard snapshot is "
                 f"T+{t0_plus_first:.0f}s (grace {SNAPSHOT_GRACE_S}s), so restorations from "
                 f"T0 are invisible to this report.")
    if unattributed:
        L.append(f"- pins down with no booked takedown: **{len(unattributed)}** "
                 f"(reported, not yet gated — the event's service label and the scoreboard "
                 f"pin name do not share a vocabulary):")
        for team, svc, down_at, up_at in unattributed[:12]:
            L.append(f"  - {team} {svc} @ {timefmt.fmt_t(down_at)} (up {timefmt.fmt_t(up_at)})")
    if not L[-1].startswith("-"):
        L.append("- nothing to report")
    L.append("")
    L.append("## Gates (docs/rehearsal-gates.md)\n")
    L.append("| side | gate | value | threshold | verdict |")
    L.append("|---|---|---|---|---|")
    for section, key, val, threshold, verdict_cell, op in gates:
        L.append(f"| {section} | {key} | {val} | "
                 f"{gate_table.op_str(threshold, op)} | {verdict_cell} |")
    L.append("")
    if no_scoreboard:
        L.append("Data limitations: no scoreboard-state.jsonl in this run dir — "
                 "down-minutes, time-to-restore, max-simultaneous-down and true "
                 "restoration counts are unavailable; red-side numbers are the "
                 "reliable record.\n")
    status = ("FAILED RUN" if no_event else "GREEN" if verdict.startswith("**GREEN")
              else "NO INTERACTION" if verdict.startswith("**NO INTERACTION")
              else "FAILED RUN" if verdict.startswith("**FAILED RUN")
              else "NOT READY")
    return "\n".join(L) + "\n", {
        # A set with no event is not scored: the number would describe a rehearsal that never
        # happened (the render still prints context, the summary must not carry a score).
        "score": None if no_event else score,
        "gates_failed": len(gates_failed), "verdict": status,
        "gates": {"pass": sum(1 for r in gates if r[4] == "PASS"),
                  "fail": len(gates_failed),
                  "na": sum(1 for r in gates if r[4] == "n/a")},
        "calibration": cal,
        "no_event": no_event,
        "coverage": {"first_snapshot_t_plus": t0_plus_first,
                     "grace_s": SNAPSHOT_GRACE_S, "gap": coverage_bad},
        "unattributed_down": [{"team": t, "service": s_, "down_at": d, "up_at": u}
                              for t, s_, d, u in unattributed],
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
