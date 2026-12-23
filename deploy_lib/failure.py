from common.utils import degradation_summary, degradations


def record_degradations(ctx):
    entries = degradations()
    # ALWAYS record the key, even when empty: a gate cannot tell "clean" from "never ran" if the success path writes nothing.
    ctx.state["degradations"] = entries
    if not entries:
        return
    print(f"\n  [!] {len(entries)} tolerated failure(s) this run — the deploy continued "
          f"past each of them:")
    for item in degradation_summary():
        count = f" x{item['count']}" if item["count"] > 1 else ""
        print(f"      - {item['what']}{count}: {item['detail'][:120]}")
    print("      (recorded in the state document as `degradations`; verify-competition "
          "surfaces them)")
