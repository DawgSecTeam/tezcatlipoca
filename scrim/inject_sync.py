import calendar
import json
import subprocess
import time
from pathlib import Path

from scrim import quotient_api
from scrim.core import log


def _inject_reanchor_plan(comp_injects, remote_injects):
    by_title = {}
    for r in remote_injects or []:
        title = r.get("Title")
        if title:
            by_title.setdefault(title, r)
    updates, missing = [], []
    for inj in comp_injects:
        r = by_title.get(inj["title"])
        if r is None:
            missing.append(inj["title"])
            continue

        updates.append((str(r["ID"]),
                        {"open-time": inj["open_time"],
                         "due-time": inj["due_time"],
                         "close-time": inj["close_time"]},
                        list(r.get("InjectFileNames") or [])))
    return updates, missing


# Returns False on any engine-side refusal so the caller can count and warn — never raises mid-staging.
def _create_inject(creds, jar, inj):
    cmd = ["curl", "-s", "--max-time", "20", "-b", jar, "-X", "POST",
           f"http://{creds['ENGINE_IP']}/api/injects/create",
           "-F", f"title={inj['title']}",
           "-F", f"description={inj.get('description') or ''}",
           "-F", f"open-time={inj['open_time']}",
           "-F", f"due-time={inj['due_time']}",
           "-F", f"close-time={inj['close_time']}"]
    for fpath in inj.get("files") or []:
        cmd += ["-F", f"files=@{fpath}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True).stdout or ""
    except OSError as e:
        log(f"WARNING: inject create spawn failed for {inj['title']!r}: {e}")
        return False
    if quotient_api.json_error(out):
        return False
    log(f"created missing inject {inj['title']!r} on the engine clock "
        f"(open {inj['open_time'][11:16]} due {inj['due_time'][11:16]} "
        f"close {inj['close_time'][11:16]})")
    return True


# keep-files must re-list every attachment: UpdateInject deletes any not listed.
def reanchor_injects(args, comp, creds):
    from config.injects_config import load_injects, resolve_inject_times

    injects = load_injects(comp)
    if not injects:
        return
    for inj in injects:
        if not (inj["open_offset_min"] <= inj["due_offset_min"] <= inj["close_offset_min"]):
            raise SystemExit(
                f"  ERROR: inject {inj['title']!r} offsets are unordered — need "
                f"open {inj['open_offset_min']} <= due {inj['due_offset_min']} <= close "
                f"{inj['close_offset_min']}; fix competitions/{comp.name}/injects/.")
    resolve_inject_times(injects)
    jar = str(Path(args.run_dir) / ".jar-reanchor")
    quotient_api._qlogin(creds, "admin", jar)
    r = quotient_api.qget(creds, "admin", jar, "/api/injects")
    try:
        remote = json.loads(r.stdout)
        if not isinstance(remote, list):
            raise ValueError(str(remote)[:80])
    except Exception:
        log(f"WARNING: inject re-anchor skipped — /api/injects unreadable: {(r.stdout or '')[:120]}")
        return
    updates, missing = _inject_reanchor_plan(injects, remote)
    if missing:
        by_title = {inj["title"]: inj for inj in injects}
        failed = []
        for title in missing:
            if not _create_inject(creds, jar, by_title[title]):
                failed.append(title)
        if failed:
            log(f"WARNING: {len(failed)} inject(s) had no engine counterpart and could "
                f"not be created: {', '.join(failed)} — deploy phase 8 skipped them "
                "(hold-start without competition-ops start?) and the T0 fallback failed")
    n_ok = 0
    for inject_id, fields, keep_files in updates:
        cmd = ["curl", "-s", "--max-time", "15", "-b", jar, "-X", "POST",
               f"http://{creds['ENGINE_IP']}/api/injects/{inject_id}"]
        for key, value in fields.items():
            cmd += ["-F", f"{key}={value}"]
        for fn in keep_files:
            cmd += ["-F", f"keep-files={fn}"]
        out = subprocess.run(cmd, capture_output=True, text=True).stdout or ""
        if quotient_api.json_error(out):
            log(f"WARNING: re-anchoring inject {inject_id} failed: {out[:120]}")
        else:
            n_ok += 1
    if updates:
        log(f"inject clocks re-anchored at T0 ({n_ok}/{len(updates)} updated, "
            f"first opens {updates[0][1]['open-time']})")
    else:
        log("no engine injects matched competitions/%s/injects/ — nothing re-anchored" % comp.name)


def _minutes_until(stamp, now=None):
    try:
        naive = time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    now = time.time() if now is None else now
    # The engine writes UTC; pick the plausible reading nearest now.
    cands = [c for c in (calendar.timegm(naive) - now, time.mktime(naive) - now)
             if -12 * 3600 <= c <= 12 * 3600]
    return min(cands, key=abs) / 60 if cands else None


def next_close_in_min(creds, team):
    jar = quotient_api.jar_path(creds["RUN_DIR"], team)
    try:
        r = quotient_api.qget(creds, team, jar, "/api/injects")
        injects = json.loads(r.stdout)
        if not isinstance(injects, list):
            return None
    except Exception:
        return None
    left = [_minutes_until(i.get("CloseTime") or "") for i in injects
            if not i.get("Submissions")]
    left = [x for x in left if x is not None and x >= 0]
    return min(left) if left else None


def inject_brief(creds, team):
    jar = quotient_api.jar_path(creds["RUN_DIR"], team)
    try:
        r = quotient_api.qget(creds, team, jar, "/api/injects")
        injects = json.loads(r.stdout)
        if not isinstance(injects, list):
            raise ValueError(f"unexpected payload: {str(injects)[:80]}")
    except Exception as e:
        return f"(inject list unavailable: {type(e).__name__}: {e})"
    if not injects:
        return "(no injects published yet)"
    now = time.time()
    lines = []

    for i in sorted(injects, key=lambda x: x.get("DueTime") or ""):
        subs = len(i.get("Submissions") or [])
        due_in = _minutes_until(i.get("DueTime") or "", now)
        close_in = _minutes_until(i.get("CloseTime") or "", now)
        closed = close_in is not None and close_in < 0
        if subs:
            state = "submitted ✓"
        elif closed:
            state = "CLOSED (missed)"
        elif due_in is not None and due_in < 0:
            state = "OPEN (overdue)"
        else:
            state = "OPEN"
        if closed:
            when = "closed"
        elif due_in is None:
            when = f"due {(i.get('DueTime') or '')[11:16]}"
        elif due_in < 0:
            when = f"OVERDUE by {-due_in:.0f}min"
        else:
            when = f"due in {due_in:.0f}min"
        if not closed and close_in is not None:
            when += f", CLOSES in {close_in:.0f}min"
        urgent = (not subs) and not closed and close_in is not None and close_in <= 30
        lines.append(f"  #{i.get('ID')} {i.get('Title')} — {when} — {state}"
                     + ("  << TASK #1: submit THIS cycle" if urgent else ""))
    return "\n".join(lines)


# Publish injects before the pre-T0 verify: a --hold-start deploy defers them and a scrim never walks that door.
def ensure_injects_created(args, comp, creds):
    from config.injects_config import load_injects, resolve_inject_times

    injects = load_injects(comp)
    if not injects:
        return
    jar = str(Path(args.run_dir) / ".jar-injects")
    quotient_api._qlogin(creds, "admin", jar)
    r = quotient_api.qget(creds, "admin", jar, "/api/injects")
    try:
        remote = json.loads(r.stdout)
        if not isinstance(remote, list):
            raise ValueError(str(remote)[:80])
    except Exception:
        log(f"WARNING: inject pre-create skipped — /api/injects unreadable: "
            f"{(r.stdout or '')[:120]}")
        return
    resolve_inject_times(injects)
    _updates, missing = _inject_reanchor_plan(injects, remote)
    if not missing:
        return
    by_title = {inj["title"]: inj for inj in injects}
    created = [t for t in missing if _create_inject(creds, jar, by_title[t])]
    if len(created) != len(missing):
        log(f"WARNING: {len(missing) - len(created)} inject(s) could not be created "
            f"before T0: {', '.join(missing)}")
    else:
        log(f"published {len(created)} inject(s) before T0 (prepared range)")
