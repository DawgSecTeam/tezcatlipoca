import os

from scrim import llm_endpoints


def blue_ep(args, n):
    base = getattr(args, f"blue{n}_base_url", None)
    if base:
        return base, (getattr(args, f"blue{n}_model", None) or args.blue_model)
    return args.blue_base_url, args.blue_model


def api_key(base_url=None, local=None):
    """Resolved from the table, never invented: a declared key env that is unset raises (degrading to "local" caused silent 401s)."""
    ep = llm_endpoints.lookup(base_url) if base_url else None
    if ep and ep.key_env:
        key = (os.environ.get(ep.key_env) or "").strip()
        if key:
            return key
        raise RuntimeError(
            f"{ep.name}: {ep.key_env} is not set — refusing to drive {ep.base_url} without its "
            "key (set it where the driver reads env, e.g. ~/tez-engine.env on the run host)")
    gateway = (os.environ.get(llm_endpoints.OPERATOR_KEY_ENV) or "").strip()
    if gateway:
        return gateway
    for var in ("OPENROUTER_API_KEY",):
        if os.environ.get(var):
            return os.environ[var]
    if local or (base_url is not None and ep is None):
        return "local"
    raise RuntimeError("no API key: set OPENROUTER_API_KEY (or the provider's key env)")


def provider_key(base_url):
    return llm_endpoints.provider_name(base_url)


def key_env_name(base_url):
    return llm_endpoints.key_env(base_url)


def effort_json(effort):
    if not effort:
        return ""
    return f',\n          "options": {{ "reasoning_effort": "{effort}" }}'
