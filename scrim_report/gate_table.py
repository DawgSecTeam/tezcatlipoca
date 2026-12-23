RESTORE_TTR_GATE_MIN = 15
# render.py caps the per-run threshold at what red alone can take down (re-kills need blue to restore first).
TAKEDOWNS_GATE = 6


GATES = {
    "red": [("takedowns", TAKEDOWNS_GATE, ">="), ("min_team_takedowns", 1, ">="),
            ("restore_reactions", 3, ">="),
            ("distinct_tactics", 4, ">="), ("windows_footholds", 1, ">="),
            ("max_simultaneous_down", 4, ">="), ("stalls", 0, "==")],
    # min_team_takedowns: the aggregate gate can be satisfied by hammering one team.
    # evictions is deliberately NOT a gate: red's health checks only see SSH-class footholds, so zero is an observability gap.
    "blue": [("cycles_rc0", 2, ">="), ("restorations", 2, ">="),
             ("injects", 2, ">="), ("notebook_entries", 10, ">="),
             ("timeouts", 2, "<=")],
}


def evaluate(gm, bm, thresholds=None, gates=None):
    thresholds = thresholds or {}
    gates = gates or GATES
    rows = []
    for section, metrics in (("red", gm), ("blue", bm)):
        for key, threshold, op in gates[section]:
            threshold = thresholds.get(key, threshold)
            val = metrics.get(key)
            if val is None:
                rows.append((section, key, "n/a", threshold, "n/a", op))
                continue
            ok = (val <= threshold if op == "<="
                  else val >= threshold if op == ">=" else val == threshold)
            rows.append((section, key, val, threshold, "PASS" if ok else "FAIL", op))
    return rows


def op_str(threshold, op="=="):
    return f"<= {threshold}" if op == "<=" else (
        f"== {threshold}" if op == "==" else f">= {threshold}")


# run.json does not record the cycle cap, so read the harness's env, falling back to 600 s.
def cycle_cap_seconds(env=None):
    import os
    raw = (env or os.environ).get("TEZ_CYCLE_TIMEOUT")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 600


def calibrate(duration_min, cycle_cap_s=None, teams=1):
    window = float(duration_min or 0) * 60
    cap = float(cycle_cap_s or cycle_cap_seconds())
    if window <= 0:
        return {"cycles": None, "affordable": None, "cap_s": cap, "window_s": 0,
                "teams": teams, "note": "no duration recorded — cadence cannot be judged"}
    lanes = max(1, int(teams or 1))
    per_lane = window / lanes
    cycles = int(per_lane // cap)
    note = (f"{int(window // 60)} min window, {int(cap)} s per cycle"
            + (f", {lanes} lanes sharing one endpoint" if lanes > 1 else ""))
    return {"cycles": cycles, "affordable": cycles >= 2, "cap_s": cap, "window_s": window,
            "teams": teams, "note": note}
