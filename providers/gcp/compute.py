from providers.gcp.client import gapi, gapi_all


def session():
    from estate import config
    from providers.gcp.client import load_credentials
    return load_credentials(config.gcp_credentials_path())


def zone():
    from estate import config
    return config.active().gcp.zone


def zone_and(instance_name):
    return f"zones/{zone()}/instances/{instance_name}"


def region():
    from estate import config
    return config.active().gcp.zone.rsplit("-", 1)[0]


def wait_op(creds, operation, timeout=900, poll=5.0):
    import time
    deadline = time.time() + timeout
    while True:
        if operation.get("error"):
            err = operation["error"]
            # Async GCE failures carry their real reason under errors[], not top-level code.
            details = "; ".join(f"{e.get('code')}: {e.get('message')}"
                                for e in err.get("errors", [])) \
                or str(err)[:300]
            raise RuntimeError(f"GCP operation failed: {details[:400]}")
        if operation.get("status") == "DONE":
            return operation
        if time.time() > deadline:
            raise RuntimeError(f"GCP operation {operation.get('name', '?')} did not "
                               f"finish within {timeout}s (status {operation.get('status')})")
        time.sleep(poll)
        target = operation.get("selfLink")
        if not target:
            break
        import requests
        from providers.gcp.client import access_token, gcp_session
        try:
            response = gcp_session().get(target, headers={
                "Authorization": f"Bearer {access_token(creds)}"}, timeout=60)
            response.raise_for_status()
        except requests.RequestException as e:
            if time.time() > deadline:
                raise RuntimeError(f"GCP operation {operation.get('name', '?')} polling "
                                   f"failed past the deadline: {e}") from e
            continue
        operation = response.json()
    raise RuntimeError("GCP operation has no selfLink to poll")


def instances(creds, label_filter=None, zone_name=None):
    params = {}
    if label_filter:
        params["filter"] = " ".join(f"labels.{k}={v}" for k, v in label_filter)
    scoped = f"zones/{zone_name or zone()}/instances"
    return gapi_all(creds, scoped, params=params)


def instance(creds, name, zone_name=None):
    try:
        return gapi(creds, "GET", f"zones/{zone_name or zone()}/instances/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def disks(creds):
    return gapi_all(creds, f"zones/{zone()}/disks")


def images(creds, label_filter=None):
    params = {}
    if label_filter:
        params["filter"] = " ".join(f"labels.{k}={v}" for k, v in label_filter)
    return gapi_all(creds, "global/images", params=params)


def image(creds, name):
    try:
        return gapi(creds, "GET", f"global/images/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def newest_family_image(creds, image_project, family):
    return gapi(creds, "GET",
                f"https://compute.googleapis.com/compute/v1/projects/{image_project}/"
                f"global/images/family/{family}")


def default_service_account(creds):
    # Cached per service account: every instance create reads it, and a swallowed failure here would silently boot the box WITHOUT the SA — the auth-dead guest environment this call exists to prevent — so errors propagate
    email = _DEFAULT_SAS.get(creds["client_email"])
    if email is None:
        email = gapi(creds, "GET", "").get("defaultServiceAccount") or ""
        _DEFAULT_SAS[creds["client_email"]] = email
    return email


_DEFAULT_SAS = {}


def machine_image(creds, name):
    try:
        return gapi(creds, "GET", f"global/machineImages/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def machine_images(creds, label_filter=None):
    params = {}
    if label_filter:
        params["filter"] = " ".join(f"labels.{k}={v}" for k, v in label_filter)
    return gapi_all(creds, "global/machineImages", params=params)


def network(creds, name):
    try:
        return gapi(creds, "GET", f"global/networks/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def subnetwork(creds, name):
    try:
        return gapi(creds, "GET", f"regions/{region()}/subnetworks/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def firewall_rules(creds, network_link, prefix_tag):
    rules = gapi_all(creds, "global/firewalls")
    return [r for r in rules if r.get("network") == network_link
            and (r.get("labels") or {}).get("tz-range") == "1"
            and (r.get("labels") or {}).get("tz-comp") == prefix_tag]


def address(creds, name):
    try:
        return gapi(creds, "GET", f"regions/{region()}/addresses/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return None
        raise


def delete_op(creds, resource_url):
    try:
        operation = gapi(creds, "DELETE", resource_url)
    except RuntimeError as e:
        if "404" in str(e):
            return False
        raise
    wait_op(creds, operation)
    return True
