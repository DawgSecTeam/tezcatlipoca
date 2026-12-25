import contextlib
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path


JAR_DIRNAME = ".jars"


_JAR_LOCKS = {}


def jar_path(run_dir, account):
    d = Path(run_dir) / JAR_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    path = d / f"{account}.jar"
    if not path.exists():
        fd, tmp = tempfile.mkstemp(prefix=f".{account}-", dir=str(path.parent))
        os.close(fd)
        os.replace(tmp, path)
    return str(path)


# ONE session per account; RLock because qget -> _qlogin re-enters the same lock.
def jar_lock(account):
    return _JAR_LOCKS.setdefault(account, threading.RLock())


# A JSON error object, not substring "error" (a service may be named error*); non-JSON is not an error.
def json_error(body):
    try:
        data = json.loads(body or "")
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and "error" in data


def _qlogin(creds, user, jar):
    with jar_lock(user):
        fd, tmp = tempfile.mkstemp(prefix=f".{Path(jar).name}.", dir=str(Path(jar).parent))
        os.close(fd)
        try:
            subprocess.run(["curl", "-s", "--max-time", "15", "-c", tmp, "-X", "POST",
                            f"http://{creds['ENGINE_IP']}/api/login",
                            "-H", "Content-Type: application/json",
                            "-d", json.dumps({"username": user,
                                              "password": creds[user.upper() + "_PW"]})],
                           capture_output=True)
            if os.path.getsize(tmp) > 0:
                os.chmod(tmp, 0o600)
                os.replace(tmp, jar)
                return True
        except OSError:
            pass
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False


def qget(creds, user, jar, path):
    def _get():
        return subprocess.run(["curl", "-s", "--max-time", "15", "-b", jar,
                               f"http://{creds['ENGINE_IP']}{path}"],
                              capture_output=True, text=True)
    with jar_lock(user):
        r = _get()
        if not json_error(r.stdout):
            return r
        _qlogin(creds, user, jar)
        return _get()


def _team_tid(creds, user, jar, team):
    r = qget(creds, user, jar, "/api/teams")
    try:
        teams = json.loads(r.stdout)
    except ValueError:
        raise ValueError(f"/api/teams is not JSON: {(r.stdout or '')[:80]!r}")
    if not isinstance(teams, list):
        raise ValueError(f"/api/teams returned {str(teams)[:80]}")
    tid = next((t.get("ID") for t in teams if isinstance(t, dict) and t.get("Name") == team), None)
    if tid is None:
        raise ValueError(f"team {team!r} is not registered in /api/teams")
    return str(tid)


# Newest-first rounds: skip empty-Checks rounds (phantom DOWN); with none, unmeasured stays down (fail closed).
def services_to_rows(services):
    rows = []
    for s in services or []:
        rounds = s.get("Last10Rounds") or []
        checks = next((r.get("Checks") for r in rounds if r.get("Checks")), None) or []
        up = bool(checks) and all(c.get("Result") for c in checks)
        err = next((c.get("Error", "") for c in checks if c.get("Error") and not c.get("Result")), "")
        rows.append({"service": s["ServiceName"], "up": bool(up), "error": err[:120]})
    return rows


from quotient.preflight import preflight_to_services


def services_listing(creds, team):
    """Raw /api/services payload: a list once the engine has scored a round, null before."""
    user = "admin"
    jar = jar_path(creds["RUN_DIR"], user)
    r = qget(creds, user, jar, f"/api/services/{_team_tid(creds, user, jar, team)}")
    try:
        return json.loads(r.stdout)
    except Exception:
        raise ValueError(f"non-JSON body: {(r.stdout or '')[:80]!r}")


def parsed_status(creds, team):
    user = "admin"
    jar = jar_path(creds["RUN_DIR"], user)
    r = qget(creds, user, jar, f"/api/services/{_team_tid(creds, user, jar, team)}")
    try:
        services = json.loads(r.stdout)
    except Exception:
        raise ValueError(f"non-JSON body: {(r.stdout or '')[:80]!r}")
    if not isinstance(services, list):
        pf = qget(creds, user, jar, "/api/engine/preflight")
        try:
            doc = json.loads(pf.stdout or "null")
        except Exception:
            raise ValueError(f"preflight non-JSON body: {(pf.stdout or '')[:80]!r}")
        services = preflight_to_services(doc, team)
        if not services:
            raise ValueError(f"unexpected payload: {str(services)[:80]}")
    return services_to_rows(services)


def render_status(rows):
    return "\n".join(f"{'UP  ' if s['up'] else 'DOWN'} {s['service']:16s} {s['error'][:60]}"
                     for s in rows)


def status_text(creds, team):
    try:
        return render_status(parsed_status(creds, team))
    except Exception as e:
        return f"scoreboard unreachable ({type(e).__name__}: {e})"
