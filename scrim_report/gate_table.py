RESTORE_TTR_GATE_MIN = 15


GATES = {
    "red": [("takedowns", 6, ">="), ("restore_reactions", 3, ">="),
            ("distinct_tactics", 4, ">="), ("windows_footholds", 1, ">="),
            ("max_simultaneous_down", 4, ">="), ("stalls", 0, "=="),
            ("evictions", 1, ">=")],
    # blue tracks one endpoint's throughput: the teams serialise on a shared LLM lock and a real
    # cycle costs 20-30 min, so a 30-min scrim affords about one cycle per team.
    "blue": [("cycles_rc0", 2, ">="), ("restorations", 2, ">="),
             ("injects", 2, ">="), ("notebook_entries", 10, ">="),
             ("timeouts", 2, "<=")],
}


# thresholds overrides a gate's static threshold by key where the right threshold is
# per-run data (max_simultaneous_down judges against red's own max_concurrent_down_end
# pacing cap, not a hardcoded 4); gates replaces the static GATES table per section
# (used to drop a structurally inapplicable gate)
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
