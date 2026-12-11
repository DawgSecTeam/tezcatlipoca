"""freeze/unfreeze: record (or remove) the freeze record after a passing verify."""

# A freeze attests the COMPLETE gate set, never the flag-dependent subset a normal verify may
# pass over: a gate that did not run, or was waived, refuses the freeze. No override exists.

import subprocess
import time
from pathlib import Path

from verifier.context import REPO_ROOT
from verifier.model import Status

# These gates exist only when their opt-in flag ran, so a freeze needs each one PRESENT and PASS:
# a default verify's subset is not a freeze-grade verify, and the assessment says fail closed.
_FREEZE_GATES = ("services(strict)", "red_identity", "red_teams")
_PACKET_GATES = ("packet_creds", "packet_accounts")

# do_freeze outcomes, mapped by the caller onto the exit status.
FROZEN = "frozen"          # the record was written
FAILED = "failed"          # a gate FAILED
INCOMPLETE = "incomplete"  # a required gate did not run / never produced a verdict
REFUSED = "refused"        # a freeze precondition (hashes, coverage, dirty code) refused


def packet_source(comp_dir):
# The Compfile's packet_source line: a packet-driven comp must freeze with its packet gates.
    try:
        lines = (Path(comp_dir) / "Compfile").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0] == "packet_source":
            return parts[1].strip()
    return None


def freeze_gaps(results, packet_required=False):
# (did_not_run, unproven, failing) for a freeze: every gating result must PASS, and the
#     flag-dependent gates must be present — a waived SKIP is not a pass.
    required = _FREEZE_GATES + (_PACKET_GATES if packet_required else ())
    by_name = {r.name: r for r in results}
    missing = [name for name in required if name not in by_name]
    unproven, failing = [], []
    for result in results:
        if result.name not in required and not result.gating:
            continue
        if result.status is Status.PASS:
            continue
        (failing if result.status is Status.FAIL else unproven).append(result.name)
    return missing, unproven, failing


def git_dirty_lines(repo_root=None):
# Uncommitted paths at the repo root, or None when git cannot answer — an unverifiable tree must never read as clean.
    try:
        out = subprocess.run(["git", "status", "--porcelain"],
                             cwd=str(repo_root or REPO_ROOT),
                             capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return [line for line in out.stdout.splitlines() if line.strip()]


def freeze_hashes(comp_dir):
    from engine.template_freeze import load_template_hashes
    return load_template_hashes(comp_dir) or None


def do_freeze(comp_dir, results, coverage_passed):
# Records the template hashes this verify just passed against plus the code commit; refused unless
#     the COMPLETE gate set passed. Returns one of the outcome constants above.
    from engine.template_freeze import code_path_dirty, git_commit_info

    source = packet_source(comp_dir)
    missing, unproven, failing = freeze_gaps(results, bool(source))
    if missing or unproven or failing:
        if missing:
            print(f"  FREEZE refused — gate(s) did not run: {', '.join(missing)}")
            print("          A freeze needs the COMPLETE gate set, not the subset a normal "
                  "verify's flags happened to enable: pass --strict-services --red-identity "
                  "--red-teams all"
                  + (f" --packet {source}" if source else "")
                  + ". There is no override.")
        if unproven:
            print(f"  FREEZE refused — gate(s) with no PASS verdict (SKIP; --allow-unverified "
                  f"does not waive a freeze): {', '.join(unproven)}")
        if failing:
            print(f"  FREEZE refused — failing gate(s): {', '.join(failing)}")
        return FAILED if failing else INCOMPLETE
    hashes = freeze_hashes(comp_dir)
    if not hashes or not (hashes.get("engine") or {}).get("hash") or not hashes.get("golden"):
        print("  FREEZE refused — no template hash record in the state document; "
              "deploy once first.")
        return REFUSED
    if not coverage_passed:
        print("  FREEZE refused — plant-coverage did not pass.")
        return REFUSED
    # A freeze taken while deploy-path CODE is uncommitted pins a commit that does not contain the
    # verified code; generated/run state is expected to be dirty after a run and only noted.
    dirty = git_dirty_lines()
    if dirty is None:
        print("  FREEZE warning — could not read the git worktree state (git unavailable "
              "or not a checkout); the frozen record may not match the code tree.")
    elif dirty:
        code_dirty = [d for d in dirty if code_path_dirty([d])]
        if code_dirty:
            shown = ", ".join(d[:70] for d in code_dirty[:3]) + (" …" if len(code_dirty) > 3 else "")
            print(f"  FREEZE refused — {len(code_dirty)} uncommitted code path(s) in the "
                  f"worktree ({shown}). Freeze LAST, after the final commit: the frozen record "
                  f"pins the commit the run was verified on. To back out before the competition "
                  f"starts: --unfreeze --confirm-unfreeze, commit, then --freeze again.")
            return REFUSED
        shown = ", ".join(d[:60] for d in dirty[:3]) + (" …" if len(dirty) > 3 else "")
        print(f"  FREEZE note — {len(dirty)} uncommitted non-code path(s) ignored for the "
              f"freeze ({shown}); only deploy-path code (.py/.tf/.sh/.j2/.ps1) blocks it.")
    gate = {r.name: r.passed for r in results if r.gating}
    record = {
        "frozen_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "code": git_commit_info(),
        "hashes": {"engine": hashes["engine"], "golden": hashes["golden"]},
        "verify_report": {"gates": gate, "plant_coverage": coverage_passed},
    }
    from estate import state
    state.update(comp_dir, lambda doc: doc.section("templates").__setitem__("frozen", record))
    print(f"  FROZEN — {state.state_path(comp_dir)} written. Engine + "
          f"{len(hashes['golden'])} golden hash(es) recorded. Rebuild is now refused on "
          f"config drift; a full teardown needs --end-of-competition.")
    return FROZEN


def do_unfreeze(comp_dir, confirm):
    if not confirm:
        print("  UNFREEZE refused — pass --confirm-unfreeze. Unfreezing mid-event "
              "defeats the freeze; it is meant for use BEFORE the competition starts.")
        return False
    from estate import state
    removed = state.update(comp_dir, lambda doc: bool(doc.section("templates").pop("frozen", None)))
    if not removed:
        print("  Nothing to unfreeze.")
        return True
    print("  UNFROZEN — the freeze record is gone.")
    return True
