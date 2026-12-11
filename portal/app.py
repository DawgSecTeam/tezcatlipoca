"""Student range portal: Quotient team login -> Proxmox web console on the team's own boxes.

Runs per competition on the scoring engine (portal_ops.deploy_portal), published on 127.0.0.1
only and reached by the dashboard's student proxy or by operator SSH forwarding. docs/portal.md has
the full design; the load-bearing rules are:

  - Isolation is enforced HERE. The console token can open any team VM of the competition, so
    every mint resolves the box from the SESSION's team (a team session can never name another
    team), and relay ids are single-use and bound to the minting session.
  - The gate: team consoles stay closed (423) until an admin opens access; admins bypass it.
  - Never log into Quotient — portal/auth.py reads the portal's minimal account file, so no
    session is touched and Quotient's event.conf (scoring/inject passwords, box checks) is
    never mounted into the portal container.

Environment (set by portal_ops in /opt/tez-portal/.env and compose.yaml):
  PORTAL_CONFIG      portal.json (boxes, nodes, console tokens)       default /config/portal.json
  PORTAL_EVENT_CONF  the portal's team/admin account file             default /config/portal-auth.conf
  PORTAL_STATE_DIR   access.json (gate) + access.log                  default /state
  PORTAL_SECRET_KEY  session-cookie signing key (required)
  PORTAL_OPEN        1 = gate starts open when no access.json exists yet
  PORTAL_COOKIE_SECURE  0 to allow the cookie over plain http (default 1)
  PORTAL_DIST        the built frontend (portal/frontend, Vite)       default ./frontend/dist
"""

import asyncio
import hmac
import re
import secrets
import json
import os
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

try:  # package import (tests) or flat import (the container runs `uvicorn app:app`)
    from portal.auth import EventConfAuth
    from portal.console import ConsoleBroker, ConsoleError
    from portal import ops_sync
except ImportError:  # pragma: no cover - container layout
    from auth import EventConfAuth
    from console import ConsoleBroker, ConsoleError
    import ops_sync

DIST_DIR = Path(__file__).resolve().parent / "frontend" / "dist"
SESSION_MAX_AGE = 12 * 3600
LOGIN_WINDOW = 300       # seconds
LOGIN_MAX_FAILS = 10     # per client IP per window
CONSOLE_WINDOW = 60      # seconds
CONSOLE_MAX_MINTS = 30   # per authenticated session per window
GATE_POLL_S = 2.0        # out-of-band portal-access.py close detection interval


# state/access.json: {open, opened_at, opened_by} — re-read per request, because the CLI
# toggle in portal_ops writes it out-of-band
class AccessGate:
    def __init__(self, state_dir, default_open=False):
        self.path = Path(state_dir) / "access.json"
        self.default_open = default_open
        self._lock = threading.Lock()

    def get(self):
        try:
            data = json.loads(self.path.read_text())
            return {"open": bool(data.get("open")), "opened_at": data.get("opened_at"),
                    "opened_by": data.get("opened_by")}
        except (OSError, ValueError):
            return {"open": self.default_open, "opened_at": None, "opened_by": None}

    def set(self, is_open, who):
        data = {"open": bool(is_open), "opened_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "opened_by": who}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, self.path)
        return data


class AccessLog:
    # JSON-lines audit trail, collected into .automated-tests/<run-id>/ at teardown
    def __init__(self, state_dir):
        self.path = Path(state_dir) / "access.log"
        self._lock = threading.Lock()

    def write(self, event, **fields):
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields})
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a") as f:
                    f.write(line + "\n")
        except OSError:
            pass  # an unwritable log must never take the console down


class LoginLimiter:
    def __init__(self, window=LOGIN_WINDOW, max_fails=LOGIN_MAX_FAILS, clock=time.monotonic):
        self.window, self.max_fails, self.clock = window, max_fails, clock
        self._fails = defaultdict(deque)
        self._prune_at = 0.
        self._lock = threading.Lock()

    def blocked(self, key):
        with self._lock:
            now = self.clock()
            cutoff = now - self.window
            if now >= self._prune_at:
                self._fails = defaultdict(deque, {ip: q for ip, q in self._fails.items() if q[-1] >= cutoff})
                self._prune_at = now + self.window
            q = self._fails[key]
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                self._fails.pop(key, None)
            return len(q) >= self.max_fails

    def fail(self, key):
        with self._lock:
            self._fails[key].append(self.clock())


# state/requests.json: the team -> operator reset-request queue. The dashboard's ops sync is the
# resolution authority — a status it returns for an id always wins locally, so an operator's
# Approve/Deny and the reset run's outcome surface here with no dashboard -> portal path.
# A team may hold ONE open request per box (pending or approved).
class ResetRequests:
    OPEN = ("pending", "approved")

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "requests.json"
        self._lock = threading.Lock()

    def _read(self):
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _write(self, rows):
        # callers hold the lock: one writer at a time is already guaranteed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(rows))
        os.replace(tmp, self.path)

    def all(self):
        return self._read()

    def for_team(self, team):
        return [r for r in self._read() if r.get("team") == team]

    def add(self, team, box, who):
        with self._lock:
            rows = self._read()
            if any(r.get("team") == team and r.get("box") == box
                   and r.get("status") in self.OPEN for r in rows):
                return None
            row = {"id": (max((r["id"] for r in rows), default=0) + 1),
                   "team": team, "box": box, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                   "by": who, "status": "pending"}
            self._write(rows + [row])
            return row

    def set_status(self, request_id, status):
        with self._lock:
            rows = self._read()
            for r in rows:
                if r.get("id") == request_id:
                    if r["status"] == status:
                        return False
                    r["status"] = status
                    self._write(rows)
                    return True
            return False


# The console token can open any team VM, so isolation is enforced HERE: every mint resolves
# the box from the SESSION's team, and relay ids are single-use and bound to the minting session.
# Never log into Quotient (one session per account) — auth.py reads event.conf.
def _public_box(box):
    return {"name": box["name"], "os": box.get("os", "linux"), "ip": box.get("ip"),
            "firewall": bool(box.get("firewall"))}


def create_app(config_path, event_conf_path, state_dir, secret_key, *, broker=None,
               default_open=False, cookie_secure=True, dist_dir=DIST_DIR, limiter=None,
               ops_url="", ops_token="", student_secret=""):
    config = json.loads(Path(config_path).read_text())
    teams = config.get("teams") or {}
    packet_markdown = config.get("packet")
    auth = EventConfAuth(event_conf_path)
    gate = AccessGate(state_dir, default_open=default_open)
    log = AccessLog(state_dir)
    limiter = limiter or LoginLimiter()
    console_limiter = LoginLimiter(window=CONSOLE_WINDOW, max_fails=CONSOLE_MAX_MINTS)
    active_team_sockets = set()
    broker = broker if broker is not None else ConsoleBroker(config.get("nodes") or {})
    requests_store = ResetRequests(state_dir)
    if ops_url and ops_token:
        ops_sync.start(requests_store, ops_url, ops_token)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.requests_store = requests_store   # tests + future admin tooling reach the queue here
    app.add_middleware(SessionMiddleware, secret_key=secret_key, session_cookie="tez_portal",
                       max_age=SESSION_MAX_AGE, same_site="lax", https_only=cookie_secure)

    def student_scope(request):
        publication = request.headers.get("x-tez-student-event")
        if not publication:
            return None
        supplied = request.headers.get("x-tez-student-key", "").encode()
        if not (student_secret and hmac.compare_digest(supplied, student_secret.encode())
                and re.fullmatch(r"[a-f0-9]{32}", publication)):
            return ""
        return publication

    @app.middleware("http")
    async def student_boundary(request, call_next):
        publication = student_scope(request)
        if publication == "" or (publication and request.url.path.startswith("/api/admin")):
            return err(404, "not found")
        return await call_next(request)

    def session(request):
        s = request.session
        publication = student_scope(request)
        s.pop("display", None)
        if not s.get("role") or time.time() - s.get("iat", 0) > SESSION_MAX_AGE:
            return None
        if publication == "" or s.get("publication") != publication:
            return None
        if s["role"] == "team" and s.get("team") not in teams:
            return None
        if publication and s["role"] != "team":
            return None
        return s

    def err(status, msg):
        return JSONResponse({"detail": msg}, status_code=status)

    def client_ip(request):
        if student_scope(request):
            return request.headers.get("x-tez-student-ip") or "public"
        return request.client.host if request.client else "?"

    def same_origin(request):
        origin = request.headers.get("origin")
        if not origin:
            return True
        if student_scope(request):
            return origin == request.headers.get("x-tez-student-origin")
        return origin.split("://", 1)[-1] == request.headers.get("host")

    def resolve_box(s, team_req, box_name):
        if s["role"] == "team":
            if team_req and team_req != s["team"]:
                return None, err(403, "not your team")
            team_key = s["team"]
        else:
            team_key = team_req
            if team_key not in teams:
                return None, err(404, "unknown team")
        box = next((b for b in teams[team_key]["boxes"] if b["name"] == box_name), None)
        if box is None:
            # Same answer whether the box exists on another team or nowhere: a team session learns
        # nothing about other teams' lineups.
            return None, err(403 if s["role"] == "team" else 404, "no such box on this team")
        return (team_key, box), None

    @app.get("/healthz")
    def healthz(request: Request):
        return {"comp": config.get("comp"), "run_id": config.get("run_id"),
                "event_name": config.get("event_name"),
                "open": gate.get()["open"], "console": broker.available(),
                "student": bool(student_scope(request))}

    @app.post("/api/login")
    async def login(request: Request):
        if not same_origin(request):
            return err(403, "cross-origin request refused")
        ip = client_ip(request)
        if limiter.blocked(ip):
            log.write("login_blocked")
            return err(429, "too many failed logins — wait a few minutes")
        try:
            body = await request.json()
        except ValueError:
            return err(400, "expected JSON")
        if not isinstance(body, dict):
            return err(400, "expected a JSON object")
        username = str(body.get("username") or "").strip()
        if username.isascii() and username.isdecimal():
            username = f"team{username}"
        publication = student_scope(request)
        who = auth.check(username, str(body.get("password") or ""))
        if who is None or (publication and who[0] != "team"):
            limiter.fail(ip)
            log.write("login_failed")
            return err(401, "wrong team name or password")
        role, name = who
        if role == "team" and name not in teams:
            log.write("login_failed", user=name, why="team has no boxes in portal.json")
            return err(403, "this team has no boxes in this competition")
        request.session.clear()
        request.session.update({"role": role, "team": name if role == "team" else None,
                                "user": name, "publication": publication,
                                "sid": secrets.token_hex(16), "iat": int(time.time())})
        log.write("login", user=name, role=role)
        return {"ok": True, "role": role}

    @app.post("/api/logout")
    async def logout(request: Request):
        if not same_origin(request):
            return err(403, "cross-origin request refused")
        s = session(request)
        if s:
            log.write("logout", user=s["user"])
        request.session.clear()
        return {"ok": True}

    @app.get("/api/me")
    def me(request: Request):
        s = session(request)
        if s is None:
            return err(401, "not logged in")
        out = {"role": s["role"], "user": s["user"],
               "event_name": config.get("event_name"),
               "scoreboard_url": config.get("scoreboard_url"),
               "has_packet": bool(packet_markdown),
               "access": gate.get(), "console": broker.available()}
        vpn_cfg = config.get("vpn") or {}
        enrollment = (vpn_cfg.get("teams") or {}).get(s.get("team"))
        if enrollment:
            out["vpn"] = {"server_url": vpn_cfg["server_url"], **enrollment}
        if s["role"] == "team":
            out["team"] = s["team"]
            out["boxes"] = [_public_box(b) for b in teams[s["team"]]["boxes"]]
        else:
            out["teams"] = {k: [_public_box(b) for b in v["boxes"]] for k, v in teams.items()}
        return out

    @app.get("/api/packet")
    def packet(request: Request):
        if session(request) is None:
            return err(401, "not logged in")
        if not packet_markdown:
            return err(404, "No competitor packet is available for this run.")
        return JSONResponse({"markdown": packet_markdown}, headers={"Cache-Control": "no-store"})

    @app.post("/api/console")
    async def console(request: Request):
        if not same_origin(request):
            return err(403, "cross-origin request refused")
        s = session(request)
        if s is None:
            return err(401, "not logged in")
        try:
            body = await request.json()
        except ValueError:
            return err(400, "expected JSON")
        if not isinstance(body, dict):
            return err(400, "expected a JSON object")
        picked, problem = resolve_box(s, body.get("team"), str(body.get("box") or ""))
        if problem:
            log.write("console_refused", user=s["user"], why=problem.status_code)
            return problem
        team_key, box = picked
        if s["role"] == "team" and not gate.get()["open"]:
            return err(423, "box access has not opened yet")
        if not broker.available(box):
            return err(503, "console access is not configured for this competition")
        owner = s.get("sid") or f"{s['user']}:{s['iat']}"
        if console_limiter.blocked(owner):
            log.write("console_rate_limited", user=s["user"], team=team_key, box=box["name"])
            return err(429, "too many console requests — wait a moment")
        console_limiter.fail(owner)
        try:
            minted = await broker.mint(box, owner)
        except ConsoleError as e:
            log.write("console_error", user=s["user"], team=team_key, box=box["name"],
                      error=str(e)[:200])
            return err(502, "could not open the console" if student_scope(request)
                       else f"could not open the console: {e}")
        log.write("console_open", user=s["user"], team=team_key,
                  box=box["name"])
        return {"relay_id": minted["relay_id"], "password": minted["password"],
                "ws_path": f"/console/ws/{minted['relay_id']}", "box": _public_box(box),
                "team": team_key}

    @app.websocket("/console/ws/{relay_id}")
    async def console_ws(websocket: WebSocket, relay_id: str):
        if not same_origin(websocket):
            await websocket.close(code=4403)
            return
        s = session(websocket)
        valid = s and (s["role"] != "team" or gate.get()["open"])
        entry = broker.take(relay_id, s.get("sid") or f"{s['user']}:{s['iat']}") if valid else None
        if entry is None:
            await websocket.close(code=4403)
            return
        wanted = websocket.scope.get("subprotocols") or []
        await websocket.accept(subprotocol="binary" if "binary" in wanted else None)
        started = time.time()
        is_team = s.get("role") == "team"
        if is_team:
            active_team_sockets.add(websocket)

        async def _watch_gate():
            while gate.get()["open"]:
                await asyncio.sleep(GATE_POLL_S)

        relay_task = asyncio.create_task(broker.relay(websocket, entry))
        watch_task = asyncio.create_task(_watch_gate()) if is_team else None
        tasks = [relay_task] + ([watch_task] if watch_task else [])
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if relay_task in done and relay_task.exception() is not None:
                raise relay_task.exception()
            if watch_task and watch_task in done:
                log.write("console_revoked", user=s.get("user"), box=entry.get("box"),
                          why="access_closed")
        except Exception as e:  # noqa: BLE001 - logged; the browser sees the close
            log.write("console_error", user=s.get("user"), box=entry.get("box"),
                      error=f"{type(e).__name__}: {e}"[:200])
        finally:
            active_team_sockets.discard(websocket)
            log.write("console_close", user=s.get("user"), box=entry.get("box"),
                      seconds=int(time.time() - started))
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass

    def admin_session(request):
        s = session(request)
        if s is None:
            return None, err(401, "not logged in")
        if s["role"] != "admin":
            return None, err(403, "admin only")
        return s, None

    @app.get("/api/admin/access")
    def access_get(request: Request):
        _s, problem = admin_session(request)
        return problem or gate.get()

    @app.post("/api/admin/access")
    async def access_set(request: Request):
        if not same_origin(request):
            return err(403, "cross-origin request refused")
        s, problem = admin_session(request)
        if problem:
            return problem
        try:
            body = await request.json()
        except ValueError:
            return err(400, "expected JSON")
        if not isinstance(body, dict):
            return err(400, "expected a JSON object")
        data = gate.set(bool(body.get("open")), s["user"])
        if not data["open"]:
            for ws in list(active_team_sockets):
                try:
                    await ws.close(code=4423)
                except Exception:  # noqa: BLE001
                    pass
        log.write("gate", user=s["user"], open=data["open"])
        return data

    @app.get("/api/admin/teams")
    def admin_teams(request: Request):
        _s, problem = admin_session(request)
        if problem:
            return problem
        return {k: {"identifier": v.get("identifier"),
                    "boxes": [_public_box(b) for b in v["boxes"]]} for k, v in teams.items()}

    @app.get("/api/admin/log")
    def admin_log(request: Request):
        _s, problem = admin_session(request)
        if problem:
            return problem
        try:
            lines = log.path.read_text().splitlines()[-200:]
        except OSError:
            lines = []
        entries = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                # One truncated line (a crash mid-write) must not 500 the whole audit view.
                entries.append({"malformed": True, "raw": line[:200]})
        return {"entries": entries}

    @app.post("/api/requests")
    async def request_reset(request: Request):
        if not same_origin(request):
            return err(403, "cross-origin request refused")
        s = session(request)
        if s is None:
            return err(401, "not logged in")
        try:
            body = await request.json()
        except ValueError:
            return err(400, "expected JSON")
        if not isinstance(body, dict):
            return err(400, "expected a JSON object")
        picked, problem = resolve_box(s, body.get("team"), str(body.get("box") or ""))
        if problem:
            return problem
        team_key, box = picked
        row = requests_store.add(team_key, box["name"], s["user"])
        if row is None:
            return err(409, "a reset is already requested or running for this box")
        log.write("reset_request", user=s["user"], team=team_key, box=box["name"])
        return row

    @app.get("/api/requests")
    def list_requests(request: Request):
        s = session(request)
        if s is None:
            return err(401, "not logged in")
        rows = requests_store.all() if s["role"] == "admin" else requests_store.for_team(s["team"])
        return {"requests": list(reversed(rows))}

    # /assets from dist, every other GET falls through to index.html (react-router owns / and
    # /console/<team>/<box>). Registered last so it can never shadow a route above.
    dist = Path(dist_dir) if dist_dir else None
    if dist and dist.is_dir():
        if (dist / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{path:path}")
        def spa(path: str, request: Request):
            if path.startswith(("api/", "console/ws/")) or path == "healthz":
                raise HTTPException(404)
            f = dist / path
            if path and f.is_file() and dist.resolve() in f.resolve().parents:
                return FileResponse(f)
            publication = student_scope(request)
            if publication:
                html = (dist / "index.html").read_text()
                return HTMLResponse(html.replace('<base href="/">', f'<base href="/event/{publication}/">'))
            return FileResponse(dist / "index.html")
    return app


if os.environ.get("PORTAL_SECRET_KEY"):  # container entrypoint: `uvicorn app:app`
    secret = os.environ.get("PORTAL_SECRET_KEY")
    if not secret:
        raise SystemExit("PORTAL_SECRET_KEY is required")
    app = create_app(
        os.environ.get("PORTAL_CONFIG", "/config/portal.json"),
        os.environ.get("PORTAL_EVENT_CONF", "/config/portal-auth.conf"),
        os.environ.get("PORTAL_STATE_DIR", "/state"),
        secret,
        default_open=os.environ.get("PORTAL_OPEN") == "1",
        cookie_secure=os.environ.get("PORTAL_COOKIE_SECURE", "1") != "0",
        dist_dir=os.environ.get("PORTAL_DIST") or DIST_DIR,
        # Must NOT import the driver's config module: the portal runs in its own container and
        # portal_ops._SHIP ships only portal/.
        ops_url=os.environ.get("TEZ_OPS_URL", ""),
        ops_token=os.environ.get("TEZ_OPS_TOKEN", ""),
        student_secret=os.environ.get("PORTAL_STUDENT_SECRET", ""),
    )
