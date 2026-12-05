"""Quotient scoreboard gates: logins and per-team service UP/DOWN (with pin registration)."""

import json

import requests

from verifier.model import Status, bool_gate, gate_fail, gate_skip


def check_logins(base_url, teams, admin_password):
    print("\n[1/5] LOGIN")
    all_ok = True

    def try_login(username, password):
        session = requests.Session()
        try:
            r = session.post(f"{base_url}/api/login",
                             json={"username": username, "password": password}, timeout=10)
        except requests.RequestException as e:
            print(f"  FAIL  {username:<10} — request error: {e}")
            return None
        ok = r.status_code == 200
        print(f"  {'PASS' if ok else 'FAIL'}  {username:<10} — HTTP {r.status_code}")
        return session if ok else None

    admin_session = try_login("admin", admin_password)
    if admin_session is None:
        all_ok = False
    for team_name, data in teams.items():
        if try_login(team_name, data.get("password", "")) is None:
            all_ok = False
    return all_ok, admin_session


def _check_passed(check):
# Check Result truthiness with string normalization ("false"/"0" -> False).
    result = check.get("Result")
    if isinstance(result, str):
        return result.strip().lower() not in ("", "0", "false")
    return bool(result)


def check_services(base_url, admin_session, teams, strict, expected_names=frozenset()):
# Returns the service gate plus (when box_services.json pins exist) a separate `pins_registered`
#     result. pins_registered gates the scoreboard's ServiceName set against the pins' expected set.
#     Under --strict-services nothing-scored is a FAIL, not a vacuous pass; round freshness is
#     check_round_loop's job (verifier/engine.py), not this gate's.
    print("\n[2/5] SERVICES")
    name = "services(strict)" if strict else "services"

    def _pins_status(ok, detail):
        return bool_gate("pins_registered", ok, detail) if expected_names else None

    if admin_session is None:
        print("  SKIP  — no admin session (login failed).")
        out = [gate_skip(name, "no admin session (login failed)", gating=strict, label="services")]
        pins = _pins_status(False, "no admin session")
        if pins:
            # Could not be evaluated, not a proven regression — but pins are always gating.
            pins.status = Status.SKIP_UNAVAILABLE
            out.append(pins)
        return out
    try:
        r = admin_session.get(f"{base_url}/api/teams", timeout=10)
        r.raise_for_status()
        api_teams = r.json()
    except (requests.RequestException, json.JSONDecodeError, ValueError) as e:
        print(f"  FAIL  — could not fetch /api/teams: {e}")
        out = [gate_fail(name, f"could not fetch /api/teams ({str(e)[:60]})",
                     gating=strict, label="services")]
        pins = _pins_status(False, "could not fetch /api/teams")
        if pins:
            out.append(pins)
        return out

    query_ok = True
    all_up = True
    actual_names = set()
    any_service = False
    any_scored = False
    pf = _UNSET = object()
    for t in api_teams:
        tid, tname = t.get("ID"), t.get("Name", t.get("Identifier"))
        try:
            r = admin_session.get(f"{base_url}/api/services/{tid}", timeout=10)
            r.raise_for_status()
            services = r.json()
        except (requests.RequestException, json.JSONDecodeError, ValueError) as e:
            print(f"  WARN  {tname}: could not fetch services: {e}")
            query_ok = False
            all_up = False
            continue
        if services is None:
            # A range that has never been STARTED has no scoreboard rows at all — the engine
            # runs the same pins as preflight rounds into their own tables (null here is not
            # "pins missing"; cde-2026 run-84c0e45d). Read preflight before blaming the estate.
            if pf is _UNSET:
                try:
                    pf = admin_session.get(f"{base_url}/api/engine/preflight", timeout=10).json()
                except (requests.RequestException, json.JSONDecodeError, ValueError):
                    pf = None
            if pf:
                from scrim.quotient_api import preflight_to_services
                services = preflight_to_services(pf, tname)
        actual_names |= {svc.get("ServiceName", "?") for svc in services or []}
        up = 0
        unscored = 0
        down_names = []
        for svc in services or []:
            any_service = True
            name_ = svc.get("ServiceName", "?")
            rounds = svc.get("Last10Rounds") or []
            first_round = rounds[0] if rounds else None
            checks = (first_round.get("Checks") if isinstance(first_round, dict) else None) or []
            if not checks:
                unscored += 1
                continue
            any_scored = True
            if all(_check_passed(c) for c in checks):
                up += 1
            else:
                down_names.append(name_)
        total = len(services or []) - unscored
        note = f" ({unscored} not yet scored)" if unscored else ""
        print(f"  {tname}: {up}/{total} services UP{note}")
        for down in down_names:
            print(f"      DOWN: {down}")
        if down_names:
            all_up = False
    if not any_service:
        print("  (no services reported yet — engine may not have scored a round)")
    if strict and not any_service:
        print("  FAIL  --strict-services: the engine reports no services for any team.")
        all_up = False
    elif strict and not any_scored:
        print("  FAIL  --strict-services: no service has been scored yet (the engine may "
              "never have run a round) — an unscored scoreboard is not a passing one.")
        all_up = False
    if strict and not all_up:
        print("  --strict-services: some services DOWN/unscored -> counts against "
              "exit code")
    detail = f"{'UP' if all_up else 'some DOWN/unscored'} " \
             f"({'query ok' if query_ok else 'query failed'})"
    # A held range (the dashboard's default deploy) has never run a round, so it has no
    # service rows anywhere — not even the preflight fallback on an engine without that
    # route. Its pins are unknowable yet, not missing; grading them FAIL red-flags a
    # healthy prepared range (live: run-014b473b, all 10 pins "missing" on a range that
    # had not started).
    started = None
    if expected_names and not any_service:
        try:
            state = admin_session.get(f"{base_url}/api/engine", timeout=10).json()
            started = (bool(state.get("competition_started"))
                       if isinstance(state, dict) else None)
        except (requests.RequestException, ValueError):
            started = None
    if expected_names and not any_service and started is False:
        print("  SKIP  — pin registration: the competition has not started yet (a held "
              "range registers its pins with the first scored round; re-verify after start).")
        return [bool_gate(name, all_up, f"{detail} (competition not started)",
                          gating=strict, label="services"),
                gate_skip("pins_registered", "competition not started yet", gating=False)]
    pins_ok = True
    if expected_names:
        missing = sorted(expected_names - actual_names)
        extras = sorted(actual_names - expected_names)
        if missing:
            print(f"  FAIL  pin(s) never registered on the scoreboard: {', '.join(missing)}")
            print("        (a pin whose check never registered scores nothing — the "
                  "regression-4x1 same-TYPE collapse shape)")
            pins_ok = False
        else:
            print(f"  EXPECTED-PINS  all {len(expected_names)} pinned checks registered")
        if extras:
            print(f"  WARN  scoreboard services not derived from box_services.json: {', '.join(extras)}")
    out = [bool_gate(name, all_up, detail, gating=strict, label="services")]
    # A failing pin gate must name what never registered: "12 pinned checks" reads as a count,
    # not a verdict (live: scrim-one pre-T0 verify, where only the console named the services).
    pins = _pins_status(pins_ok, f"{len(expected_names)} pinned checks" if pins_ok
                        else f"missing: {', '.join(missing)}")
    if pins:
        out.append(pins)
    return out
