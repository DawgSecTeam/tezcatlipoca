"""Validate competition-authored inputs at the deploy boundary.

Compfile, boxes.json and packet-published passwords come from the competition-definition supply
chain. Every downstream reader treats these values as data (shell/PowerShell command text, guest
config, file paths), so a value outside the grammars below is a refusal here — before any side
effect, including --plan-only, which used to read no config at all.
"""

import json
import re
from pathlib import Path

from common.constants import MAX_BOXES_PER_TEAM
from common.utils import compfile_value


# A git ref reaches `git clone --branch {ref}` unquoted in older code: plain ref text only.
_REF_RE = re.compile(r"^(?:[0-9a-f]{40}|[A-Za-z0-9][A-Za-z0-9._/-]{0,99})$")
# The composed team domain reaches AD and `realm list | grep` probes.
_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_BOX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_TEMPLATE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DNAT_SPEC_RE = re.compile(r"^(\d{1,5})->(?:\{tid\}|(?:\{tid\}|\d{1,3})(?:\.(?:\{tid\}|\d{1,3})){3})$")
_RED_YAML_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.(?:ya?ml)$")
_TRANSPORTS_RE = re.compile(r"^(?:all|[a-z][a-z-]{0,15}(?:,[a-z][a-z-]{0,15})*)$")
_URL_RE = re.compile(r"^https?://[^\s\"'`$;|&<>]{1,200}$")
# Written into the engine's CSV credlist and guest auth commands; no whitespace, commas, quotes,
# backticks, backslashes or control characters.
_SECRET_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f,\"'`\\]")


def _fail(message):
    raise SystemExit(f"  ERROR: {message}")


def _is_ipv4(value):
    try:
        import ipaddress
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def validate_compfile(comp_dir):
    path = Path(comp_dir) / "Compfile"
    if not path.exists():
        return
    ref = compfile_value(path, "quotient_ref")
    if ref and not _REF_RE.match(ref):
        _fail(f"Compfile quotient_ref {ref!r} is not a git ref (branch, tag or 40-hex SHA) — "
              "it is interpolated into the engine's clone command.")
    prefix = compfile_value(path, "domain_prefix", "team")
    suffix = compfile_value(path, "domain_suffix", ".local")
    domain = f"{prefix}101{suffix}"
    if not _DOMAIN_RE.match(domain):
        _fail(f"Compfile domain_prefix/domain_suffix compose {domain!r}, not a valid DNS name "
              "(they are used verbatim in AD forest creation and membership probes).")
    transports = compfile_value(path, "red.c2_prep_transports")
    if transports and not _TRANSPORTS_RE.match(transports):
        _fail(f"Compfile red.c2_prep_transports {transports!r} must be 'all' or a comma list of "
              "lower-case transport names.")
    red_yaml = compfile_value(path, "red_yaml")
    if red_yaml and not _RED_YAML_RE.match(red_yaml):
        _fail(f"Compfile red_yaml {red_yaml!r} must be a bare .yaml/.yml file name (no path).")
    dnat = compfile_value(path, "firewall_dnat")
    for spec in (part.strip() for part in dnat.split(",") if part.strip()):
        match = _DNAT_SPEC_RE.match(spec)
        if not match or not 1 <= int(match.group(1)) <= 65535:
            _fail(f"Compfile firewall_dnat entry {spec!r} must be <port>-><ip> or "
                  "<port>->{tid}; it is embedded in each team's firewall config.")
    callback_port = compfile_value(path, "red.c2_callback_port")
    if callback_port and not (callback_port.isdigit() and 1 <= int(callback_port) <= 65535):
        _fail(f"Compfile red.c2_callback_port {callback_port!r} must be a port number.")
    c2_ip = compfile_value(path, "red.c2_ip")
    if c2_ip and not _is_ipv4(c2_ip):
        _fail(f"Compfile red.c2_ip {c2_ip!r} must be an IPv4 address.")
    clef_url = compfile_value(path, "red.clef_url")
    if clef_url and not _URL_RE.match(clef_url):
        _fail(f"Compfile red.clef_url {clef_url!r} must be an http(s) URL.")


def validate_boxes(boxes):
    if not isinstance(boxes, list) or not boxes:
        _fail("boxes.json must be a non-empty JSON list of box objects.")
    if len(boxes) > MAX_BOXES_PER_TEAM:
        _fail(f"boxes.json lists {len(boxes)} box types; the limit is {MAX_BOXES_PER_TEAM} "
              "(vmid = 200 + identifier*10 + box_index, so more would run past the team's vmid "
              "block into another team's).")
    names, octets = set(), set()
    for index, box in enumerate(boxes):
        where = f"boxes.json[{index}]"
        if not isinstance(box, dict):
            _fail(f"{where} must be a JSON object.")
        name = box.get("name")
        if not isinstance(name, str) or not _BOX_NAME_RE.match(name):
            _fail(f"{where}.name {name!r} must match [A-Za-z0-9][A-Za-z0-9._-]* "
                  "(it names VMs, report files and nakon marker paths).")
        if name in names:
            _fail(f"{where}.name {name!r} is duplicated.")
        names.add(name)
        template = box.get("template")
        if not isinstance(template, str) or not _TEMPLATE_RE.match(template):
            _fail(f"{where}.template {template!r} must be a template name.")
        # The unmanaged in-path appliance owns the team gateway (.1); every managed box that
        # gets cloud-init/PS configuration sits in 2..254, so a typo cannot become the gateway.
        low = 1 if (box.get("unmanaged") or box.get("in_path")) else 2
        octet = box.get("last_octet")
        if not isinstance(octet, int) or isinstance(octet, bool) or not low <= octet <= 254:
            _fail(f"{where}.last_octet {octet!r} must be an integer in {low}..254 "
                  "(it becomes 192.168.<team>.<octet>).")
        if octet in octets:
            _fail(f"{where}.last_octet {octet} collides with another box's address.")
        octets.add(octet)
        cpu = box.get("cpu")
        if cpu is not None and (not isinstance(cpu, int) or isinstance(cpu, bool)
                                or not 1 <= cpu <= 64):
            _fail(f"{where}.cpu {cpu!r} must be an integer in 1..64.")
        memory = box.get("memory_mb")
        if memory is not None and (not isinstance(memory, int) or isinstance(memory, bool)
                                   or not 256 <= memory <= 262144):
            _fail(f"{where}.memory_mb {memory!r} must be an integer in 256..262144.")
        disk = box.get("disk_gb")
        if disk is not None and (not isinstance(disk, int) or isinstance(disk, bool)
                                 or not 1 <= disk <= 4096):
            _fail(f"{where}.disk_gb {disk!r} must be null or an integer in 1..4096.")


def validate_comp_dir(comp_dir, boxes=None):
    """Validate the Compfile and boxes.json of a competition directory; returns the boxes."""
    validate_compfile(comp_dir)
    if boxes is None:
        path = Path(comp_dir) / "boxes.json"
        if not path.exists():
            return None
        try:
            boxes = json.loads(path.read_text())
        except ValueError as error:
            _fail(f"boxes.json is not valid JSON: {error}")
    validate_boxes(boxes)
    return boxes


def validate_packet_password(value, where):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or _SECRET_FORBIDDEN_RE.search(value)):
        _fail(f"{where} must be 1..128 printable characters without whitespace, commas, "
              "quotes, backticks or backslashes (it is written into the engine credlist CSV "
              "and the guests' auth commands).")


def validate_packet_passwords(data):
    """Validate a passwords.json blob: {box_password, credlists:{linux:{user:pw},domain:{...}}}."""
    if not isinstance(data, dict):
        _fail("passwords.json must be a JSON object.")
    if "box_password" in data:
        validate_packet_password(data["box_password"], "passwords.json box_password")
    credlists = data.get("credlists")
    if credlists is None:
        credlists = {}
    if not isinstance(credlists, dict):
        _fail("passwords.json credlists must be an object.")
    for kind in ("linux", "domain"):
        entries = credlists.get(kind) or {}
        if not isinstance(entries, dict):
            _fail(f"passwords.json credlists.{kind} must be an object.")
        for user, password in entries.items():
            validate_packet_password(password, f"passwords.json credlists.{kind}.{user}")
