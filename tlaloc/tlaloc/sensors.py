"""Sensors: read-only Quotient scoreboard mirror and blue-restore detector; reports, never decides."""

import time

from .errors import TlalocError
from .service_names import scored_key, service_key
from .state.schema import parse_ts

# Quotient polls every ~70s; values older than this are reported stale, not silently used.
STALE_AFTER_SEC = 300


def _check_passed(check):
    result = check.get("Result")
    if isinstance(result, str):
        return result.strip().lower() not in ("", "0", "false")
    return bool(result)


class QuotientSensor:
    """GET-only client for the scoring engine's API (session cookie + re-login)."""

    def __init__(self, base_url, admin_password, timeout=10):
        self.base_url = (base_url or "").rstrip("/")
        self.admin_password = admin_password
        self.timeout = timeout
        self.session = None
        self.calls = 0

    def _login(self):
        import requests                                     # lazy
        session = requests.Session()
        response = session.post(f"{self.base_url}/api/login",
                                json={"username": "admin",
                                      "password": self.admin_password},
                                timeout=self.timeout)
        response.raise_for_status()
        self.session = session
        return session

    def _get(self, path):
        if self.session is None:
            self._login()
        response = self.session.get(f"{self.base_url}{path}", timeout=self.timeout)
        if response.status_code == 401:
            self._login()                                   # cookie expired: once
            response = self.session.get(f"{self.base_url}{path}", timeout=self.timeout)
        response.raise_for_status()
        self.calls += 1
        return response.json()

    def teams(self):
        return [{"id": t["ID"], "name": t.get("Name", t.get("Identifier"))}
                for t in self._get("/api/teams")]

    def team_service_rounds(self):
        """Per-service scored-round history (newest first) as [(epoch, up)]."""
        out = {}
        for team in self.teams():
            services = self._get(f"/api/services/{team['id']}") or []
            rows = {}
            for service in services:
                name = service.get("ServiceName", "?")
                history = []
                for scored in service.get("Last10Rounds") or []:
                    checks = (scored.get("Checks")
                              if isinstance(scored, dict) else None) or []
                    if not checks:
                        continue
                    at = parse_ts(str(scored.get("StartTime", ""))[:19])
                    history.append((at, all(_check_passed(c) for c in checks)))
                if history:
                    rows[name] = history
            out[team["name"]] = rows
        return out

    def team_service_map(self):
        """Quotient's Last10Rounds are newest-first: rounds[0] is the latest scored round."""
        return {team: {name: rows[0][1] for name, rows in services.items()}
                for team, services in self.team_service_rounds().items()}


class Sensors:
    def __init__(self, cfg, intel, world=None, log=None, client=None, now=None):
        sensors_cfg = cfg.get("sensors") or {}
        self.cfg = cfg
        self.intel = intel
        self.world = world
        self.log = log
        self.now = now or time.time
        self.enabled = bool(sensors_cfg.get("quotient_enabled", True))
        self.poll_timeout = float(sensors_cfg.get("poll_timeout_sec", 10))
        self.last_map = {}
        self.last_rounds = {}
        self.last_poll_at = None
        self.last_error = None
        self._client = client
        self.polls = 0

    @property
    def client(self):
        if self._client is None:
            url = (self.cfg["sensors"].get("quotient_url")
                   or self.intel.discover_engine_ip())
            password = self.intel.quotient_admin_password()
            if not url or not password:
                self.enabled = False
                self.last_error = "no scoreboard URL/password (blind mode?)"
                return None
            self._client = QuotientSensor(url, password, timeout=self.poll_timeout)
        return self._client

    def poll(self):
        if not self.enabled:
            return None
        client = self.client
        if client is None:
            return None
        try:
            rounds = getattr(client, "team_service_rounds", None)
            if rounds is not None:
                history = rounds()
                mapping = {team: {name: rows[0][1] for name, rows in services.items()}
                           for team, services in history.items()}
                self.last_rounds = history
            else:
                mapping = client.team_service_map()
                self.last_rounds = {}
        except TlalocError:
            raise
        except Exception as exc:                 # network/JSON/HTTP
            self.last_error = f"{type(exc).__name__}: {exc}"
            if self.log is not None:
                self.log.emit("sensor_error", source="quotient", error=self.last_error)
            return None
        self.polls += 1
        self.last_error = None
        return mapping

    def observe(self):
        """DOWN -> UP flips land in world state as blue events: read by the mercy rule and digest resp."""
        mapping = self.poll()
        if mapping is None:
            return self.last_map, self.counts(), []
        restores = diff_restores(self.last_map, mapping)
        for event in restores:
            event["target"] = self._ip_for(event["team"], event["service"])
            if self.world is not None:
                self.world.add_blue_event(event["team"], event["service"], event["target"])
        # A restore can complete entirely between two polls: no DOWN was ever observed, so
        # the edge above cannot see it. The live scoreboard plus red's own kill record is
        # enough (and is the truth the rotation logic needs).
        missed = self._missed_restores(mapping)
        for event in missed:
            if self.world is not None:
                self.world.add_blue_event(event["team"], event["service"], event["target"])
        restores += missed
        if self.log is not None and restores:
            self.log.emit("blue_restores", restores=restores, cycle_poll=self.polls)
        self.last_map = mapping
        self.last_poll_at = self.now()
        return mapping, self.counts(), restores

    def _missed_restores(self, mapping):
        """A service red took down that the scoreboard now scores UP was restored, whether
        or not red watched the DOWN state. Match on the name red aimed at, never the unit
        the effect resolved (splunk is stopped as lighttpd)."""
        out = []
        impacts = self.world.impacts() if self.world is not None else []
        for team, services in (mapping or {}).items():
            for scored, is_up in services.items():
                if not is_up:
                    continue
                ip = self._ip_for(team, scored)
                if not ip:
                    continue
                key = scored_key(scored)
                kills = [parse_ts(i["at"]) for i in impacts
                         if i.get("ip") == ip and i.get("target_service")
                         and service_key(i["target_service"]) == key]
                if not kills:
                    continue
                restores = [parse_ts(e["at"]) for e in self.world.blue_events_for(ip=ip)
                            if scored_key(e.get("service")) == key]
                if restores and max(restores) >= max(kills):
                    continue
                out.append({"team": team, "service": scored, "target": ip})
        return out

    def _ip_for(self, team, service):
        """Resolve `<box>-<label>` scoreboard service name to the box's IP."""
        box_name = str(service or "").split("-", 1)[0]
        for box in self.intel.boxes():
            if box.get("team") == team and box.get("box") == box_name:
                return box.get("ip")
        return None

    def team_service_map(self):
        return dict(self.last_map)

    def team_service_rounds(self):
        return dict(self.last_rounds)

    def counts(self):
        """(up, down) per team, or {} when the mirror is stale: a stale count can never
        prove an ROE cap, so it is refused rather than silently used (F-043)."""
        if not self.fresh():
            if self.last_map and self.log is not None:
                self.log.emit("sensor_stale",
                              age_sec=round(self.now() - (self.last_poll_at or 0)),
                              stale_after_sec=STALE_AFTER_SEC)
            return {}
        out = {}
        for team, status in (self.last_map or {}).items():
            up = sum(1 for ok in status.values() if ok)
            out[team] = (up, len(status) - up)
        return out

    def fresh(self):
        if self.last_poll_at is None:
            return False
        return (self.now() - self.last_poll_at) <= STALE_AFTER_SEC

    def status(self):
        return {"enabled": self.enabled, "polls": self.polls,
                "fresh": self.fresh(), "error": self.last_error,
                "teams": len(self.last_map)}


def diff_restores(previous, current):
    """Absent from either side is a scoring change, not a restore."""
    out = []
    for team, status in (current or {}).items():
        before = (previous or {}).get(team) or {}
        for service, is_up in status.items():
            if service in before and is_up and not before[service]:
                out.append({"team": team, "service": service})
    return out
