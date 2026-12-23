from providers.gcp import compute
from providers.gcp.client import gapi, gapi_all
from providers.gcp import naming

MGMT_CIDR = "10.224.0.0/24"
MGMT_ENGINE_IP = "10.224.0.10"

ENGINE_TAG = "tz-engine"
RED01_TAG = "tz-red01"
RED_SEGMENT_CIDR = "10.200.0.0/24"

MGMT_PORTS = ("22", "80")


def ensure_network(document, *, comp_name, run_id, team_identifiers,
                   in_path=False, red=False, engine_ports=("80",), record=print):
    creds = compute.session()
    prefix = naming.prefix(comp_name, run_id)
    vpc = naming.vpc_name(prefix)
    net = compute.network(creds, vpc)
    marker = f"tezcatlipoca {run_id}"
    if net is None:
        record(f"  network: creating VPC {vpc}")
        compute.wait_op(creds, gapi(creds, "POST", "global/networks", data={
            "name": vpc, "description": marker, "autoCreateSubnetworks": False,
            "routingConfig": {"routingMode": "REGIONAL"}}))
    elif not _owned_network(creds, net, vpc, run_id,
                            recorded=any(r["name"] == vpc for r in document.resources("network"))):
        raise RuntimeError(f"Network {vpc} lacks this run's ownership marker")
    document.record("network", "", vpc)

    def subnet(name, cidr, role, identifier=""):
        existing = compute.subnetwork(creds, name)
        if existing is None:
            record(f"  network: creating subnet {name} ({cidr})")
            compute.wait_op(creds, gapi(creds, "POST", f"regions/{compute.region()}/subnetworks", data={
                "name": name, "network": f"projects/{creds['project_id']}/global/networks/{vpc}",
                "ipCidrRange": cidr, "region": compute.region(),
                "description": f"tezcatlipoca {run_id} {role}"}))
        elif (not _in_network(creds, existing, vpc)
              or existing.get("description") != f"{marker} {role}"
              or existing.get("ipCidrRange") != cidr):
            raise RuntimeError(f"Subnet {name} does not match this run's network or CIDR")
        document.record("subnet", "", name)

    mgmt = naming.subnet_name(prefix, "mgmt")
    subnet(mgmt, MGMT_CIDR, "engine mgmt (ops ingress via the reserved external IP)")

    for identifier in team_identifiers:
        team = naming.subnet_name(prefix, "t", identifier)
        subnet(team, f"192.168.{identifier}.0/24", f"team {identifier}")
        if in_path:
            transit = naming.subnet_name(prefix, "w", identifier)
            subnet(transit, f"172.31.{identifier}.0/30", f"team {identifier} transit")
    if red:
        subnet(naming.subnet_name(prefix, "red"), "10.200.0.0/24", "red segment")

    _ensure_router_nat(creds, prefix, record)

    net_link = f"projects/{creds['project_id']}/global/networks/{vpc}"
    existing_rules = {r["name"]: r for r in gapi_all(creds, "global/firewalls")}
    _ensure_mgmt_rule(creds, prefix, net_link, record, existing_rules=existing_rules)
    # GCE DEFAULT-DENIES all ingress and custom VPCs carry no default-allow-internal: without these rules every intra-range flow dies at the target while cross-subnet packets route straight through the fabric, around the engine's isolation DROP; the per-team source rules keep team flows inside their tag
    for identifier in team_identifiers:
        _ensure_rule(creds, prefix, f"t{identifier}", net_link,
                     source=f"192.168.{identifier}.0/24",
                     target=naming.team_tag(identifier),
                     record=record, existing_rules=existing_rules)
        # GCE targetTags are instance-wide, so a broad allow here would open every port on the engine's MANAGEMENT NIC, not just the team-facing scoreboard — ports only: the scoreboard plus the C2 gateway ports the engine DNATs
        _ensure_rule(creds, prefix, f"t{identifier}-to-engine", net_link,
                     source=f"192.168.{identifier}.0/24",
                     target=ENGINE_TAG, ports=engine_ports,
                     record=record, existing_rules=existing_rules)
    if red:
        for identifier in team_identifiers:
            _ensure_rule(creds, prefix, f"red-to-t{identifier}", net_link,
                         source=RED_SEGMENT_CIDR,
                         target=naming.team_tag(identifier),
                         record=record, existing_rules=existing_rules)
        # C2 callbacks arrive SNATed from the engine's red IP, so red01 must admit RED_SEGMENT_CIDR.
        _ensure_rule(creds, prefix, "red-to-red01", net_link,
                     source=RED_SEGMENT_CIDR, target=RED01_TAG, record=record,
                     existing_rules=existing_rules)
        _ensure_rule(creds, prefix, "red-to-engine", net_link,
                     source=RED_SEGMENT_CIDR, target=ENGINE_TAG,
                     record=record, existing_rules=existing_rules)
        _ensure_ops_rule(creds, prefix, "red-mgmt", net_link, _ops_sources(),
                         ("22",), RED01_TAG, record, existing_rules=existing_rules)

    document.save()
    return {"vpc": vpc, "mgmt_subnet": mgmt, "engine_public_ip": ""}


def _ensure_router_nat(creds, prefix, record):
    router = naming.router_name(prefix)
    try:
        compute.wait_op(creds, gapi(creds, "POST", f"regions/{compute.region()}/routers", data={
            "name": router, "description": f"tezcatlipoca {prefix}",
            "network": f"projects/{creds['project_id']}/global/networks/{naming.vpc_name(prefix)}",
            "region": compute.region()}))
    except RuntimeError as e:
        if "alreadyExists" not in str(e):
            raise
        existing = gapi(creds, "GET", f"regions/{compute.region()}/routers/{router}")
        if not _in_network(creds, existing, naming.vpc_name(prefix)):
            raise RuntimeError(f"Router {router} belongs to a different network") from e
        if any(nat["name"] != naming.nat_name(prefix) for nat in existing.get("nats", ())):
            raise RuntimeError(f"Router {router} has foreign NAT configurations") from e
    # Cloud NAT has no idempotent PUT here: a NAT config that already exists fails the PATCH with 'already exists' naming the range, which is the adopt path
    try:
        compute.wait_op(creds, gapi(creds, "PATCH", f"regions/{compute.region()}/routers/{router}", data={
            "name": router, "region": compute.region(),
            "nats": [{"name": naming.nat_name(prefix),
                      "natIpAllocateOption": "AUTO_ONLY",
                      "sourceSubnetworkIpRangesToNat": "ALL_SUBNETWORKS_ALL_IP_RANGES"}]}))
    except RuntimeError as e:
        if "already exists" not in str(e).lower():
            raise
    record(f"  network: Cloud NAT ready on {router}")
    return router


def _ensure_rule(creds, prefix, role, net_link, *, source, target, ports=None, record=print,
                 existing_rules=None):
    if ports:
        allowed = [{"IPProtocol": "tcp", "ports": sorted({str(p) for p in ports})}]
    else:
        allowed = [{"IPProtocol": proto} for proto in ("tcp", "udp", "icmp")]
    body = {"name": naming.firewall_name(prefix, role), "network": net_link,
            "direction": "INGRESS",
            "allowed": allowed,
            "sourceRanges": [source], "targetTags": [target],
            "description": f"tezcatlipoca intra-range — {role}"}
    return _converge_rule(creds, body, record, existing_rules=existing_rules)


def _converge_rule(creds, body, record=print, existing_rules=None):
    name = body["name"]
    if existing_rules is not None:
        existing = existing_rules.get(name)
    else:
        listed = gapi_all(creds, "global/firewalls")
        existing = next((r for r in listed if r["name"] == name), None)
    if existing is None:
        record(f"  firewall  : creating {name} ({body['sourceRanges']} -> "
               f"{body.get('targetTags')})")
        compute.wait_op(creds, gapi(creds, "POST", "global/firewalls", data=body))
        return name
    # The API returns `network` as a full URL where the profile carries the short project path — compare by suffix, never by equality, or every pass would "converge" every rule
    def _norm(items):
        return sorted((str(a.get("IPProtocol")),
                       tuple(sorted(str(p) for p in a.get("ports") or [])))
                      for a in items or [])

    drift = []
    if not str(existing.get("network") or "").endswith(body["network"]):
        raise RuntimeError(f"Firewall {name} belongs to a different network")
    if existing.get("description") != body["description"]:
        raise RuntimeError(f"Firewall {name} lacks the range rule description")
    if sorted(existing.get("sourceRanges") or []) != sorted(body["sourceRanges"]):
        drift.append("sourceRanges")
    if sorted(existing.get("targetTags") or []) != sorted(body["targetTags"]):
        drift.append("targetTags")
    if _norm(existing.get("allowed")) != _norm(body["allowed"]):
        drift.append("allowed")
    if drift:
        record(f"  firewall  : converging {name} — {'/'.join(drift)} drifted from the profile")
        compute.wait_op(creds, gapi(creds, "PATCH", f"global/firewalls/{name}", data=body))
    return name


def _ops_sources():
    from estate import config
    sources = [s.strip() for s in (config.active().get("gcp.ingress_sources") or "").split(",")
               if s.strip()]
    if not sources:
        raise SystemExit(
            "  ERROR: gcp.ingress_sources is not set — the driver could not reach the range. "
            "It is a comma list of the OPERATOR egress addresses allowed onto the engine's "
            "SSH and scoreboard (set TEZ_GCP_INGRESS_SOURCES or the profile's [gcp]).")
    import ipaddress
    checked = []
    for source in sources:
        try:
            network = ipaddress.ip_network(source, strict=False)
        except ValueError:
            raise SystemExit(f"  ERROR: gcp.ingress_sources entry {source!r} is not a CIDR.")
        if network.prefixlen == 0:
            raise SystemExit(
                f"  ERROR: gcp.ingress_sources entry {source!r} allows the whole internet onto "
                "the engine's SSH + cleartext scoreboard — list the operator egress CIDRs.")
        checked.append(str(network))
    return checked


def _ensure_ops_rule(creds, prefix, role, net_link, sources, ports, target, record=print,
                     existing_rules=None):
    body = {"name": naming.firewall_name(prefix, role), "network": net_link,
            "direction": "INGRESS",
            "allowed": [{"IPProtocol": "tcp", "ports": list(ports)}],
            "sourceRanges": list(sources), "targetTags": [target],
            "description": f"tezcatlipoca ops — {role}"}
    return _converge_rule(creds, body, record, existing_rules=existing_rules)


def _ensure_mgmt_rule(creds, prefix, net_link, record, existing_rules=None):
    return _ensure_ops_rule(creds, prefix, "mgmt", net_link, _ops_sources(),
                            MGMT_PORTS, ENGINE_TAG, record, existing_rules=existing_rules)


def ensure_engine_route(creds, prefix, engine_name, team_identifiers=(), record=print):
    wan = naming.route_wan_name(prefix)
    via = naming.route_name(prefix)
    # Name-match over the plain list: a filtered network= query returns nothing for these routes (live 409 against a route it should have seen), so don't trust it
    listed = gapi_all(creds, "global/routes")
    have = {r["name"] for r in listed}
    network = f"projects/{creds['project_id']}/global/networks/{naming.vpc_name(prefix)}"
    if wan not in have:
        record(f"  network: engine WAN route ({wan}, priority 800, tag {ENGINE_TAG})")
        compute.wait_op(creds, gapi(creds, "POST", "global/routes", data={
            "name": wan, "network": network,
            "destRange": "0.0.0.0/0", "priority": 800,
            "nextHopGateway": (f"https://www.googleapis.com/compute/v1/projects/"
                               f"{creds['project_id']}/global/gateways/"
                               f"default-internet-gateway"),
            "tags": [ENGINE_TAG],
            "description": "tezcatlipoca — the engine's own egress (its next-hop-route "
                           "exemption is a myth; this route keeps its replies alive)"}))
    wanted = sorted(naming.team_tag(i) for i in team_identifiers)
    existing = next((r for r in listed if r["name"] == via), None)
    for route in listed:
        if route["name"] in (wan, via) and not _in_network(creds, route, prefix):
            raise RuntimeError(f"Route {route['name']} belongs to a different network")
    if existing and sorted(existing.get("tags") or []) != wanted:
        record(f"  network: re-scoping the via-engine route to this team set")
        compute.delete_op(creds, existing["selfLink"])
        have.discard(via)
    if via not in have:
        record(f"  network: team boxes' default via the engine ({via}, priority 900, "
               f"tags {', '.join(wanted) or 'none'})")
        compute.wait_op(creds, gapi(creds, "POST", "global/routes", data={
            "name": via, "network": network,
            "destRange": "0.0.0.0/0", "priority": 900,
            "nextHopInstance": (f"https://compute.googleapis.com/compute/v1/projects/"
                                f"{creds['project_id']}/{compute.zone_and(engine_name)}"),
            "tags": wanted,
            "description": f"tezcatlipoca — scored boxes default through the engine ({prefix})"}))
    return via


def _in_network(creds, item, vpc):
    return str(item.get("network") or "").endswith(
        f"projects/{creds['project_id']}/global/networks/{vpc}")


def _owned_network(creds, net, vpc, run_id, *, recorded):
    marker = f"tezcatlipoca {run_id}"
    if net.get("description"):
        return net["description"] == marker
    if recorded:
        return True
    mgmt = compute.subnetwork(creds, naming.subnet_name(vpc, "mgmt"))
    return bool(mgmt and _in_network(creds, mgmt, vpc)
                and mgmt.get("description", "").startswith(f"{marker} "))


def delete_network(creds, vpc, *, run_id, recorded=False, log=print):
    if not naming.run_hex(run_id) or not vpc.endswith(f"-{naming.run_hex(run_id)}"):
        raise RuntimeError(f"Network {vpc} does not match the teardown run ID")
    net = compute.network(creds, vpc)
    if net is not None and not _owned_network(creds, net, vpc, run_id, recorded=recorded):
        raise RuntimeError(f"Network {vpc} lacks this run's ownership marker")
    for addr in [a for a in gapi_all(creds, f"regions/{compute.region()}/addresses")
                 if a["name"].startswith(f"{vpc}-ip-")
                 and a.get("description") == f"tezcatlipoca {run_id}"]:
        compute.delete_op(creds, addr["selfLink"])
        log(f"  destroyed address {addr['name']}")
    if net is None:
        return False

    for route in [r for r in gapi_all(creds, "global/routes")
                  if r["name"] in (naming.route_name(vpc), naming.route_wan_name(vpc))
                  and _in_network(creds, r, vpc)]:
        compute.delete_op(creds, route["selfLink"])
        log(f"  destroyed route {route['name']}")
    for fw in [f for f in gapi_all(creds, "global/firewalls")
               if f["name"].startswith(f"{vpc}-fw-") and _in_network(creds, f, vpc)]:
        compute.delete_op(creds, fw["selfLink"])
        log(f"  destroyed firewall {fw['name']}")
    for router in [r for r in gapi_all(creds, f"regions/{compute.region()}/routers")
                   if r["name"] == naming.router_name(vpc) and _in_network(creds, r, vpc)]:
        if any(nat["name"] != naming.nat_name(vpc) for nat in router.get("nats", ())):
            raise RuntimeError(f"Router {router['name']} has foreign NAT configurations")
        compute.delete_op(creds, router["selfLink"])
        log(f"  destroyed router {router['name']}")
    for sub in [s for s in gapi_all(creds, f"regions/{compute.region()}/subnetworks")
                if s["name"].startswith(f"{vpc}-net-") and _in_network(creds, s, vpc)
                and s.get("description", "").startswith(f"tezcatlipoca {run_id} ")]:
        compute.delete_op(creds, sub["selfLink"])
        log(f"  destroyed subnet {sub['name']}")
    compute.delete_op(creds, net["selfLink"])
    log(f"  destroyed network {vpc}")
    return True
