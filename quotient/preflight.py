def preflight_to_services(doc, team):
    return [{"ServiceName": c.get("service_name"),
             "Last10Rounds": [{"Checks": [{"Result": bool(c.get("result")),
                                           "Error": c.get("error") or ""}]}]}
            for c in (doc or {}).get("checks", []) if c.get("team_name") == team]
