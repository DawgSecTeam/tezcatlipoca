"""Quotient /api/engine/preflight normalization shared by scrim and verifier."""


def preflight_to_services(doc, team):
    """Normalize /api/engine/preflight checks into the /api/services shape."""
    return [{"ServiceName": c.get("service_name"),
             "Last10Rounds": [{"Checks": [{"Result": bool(c.get("result")),
                                           "Error": c.get("error") or ""}]}]}
            for c in (doc or {}).get("checks", []) if c.get("team_name") == team]
