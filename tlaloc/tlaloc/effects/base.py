import re
import shlex
from dataclasses import dataclass, field

from ..errors import EffectParamError

ALL_TAGS = {"access", "c2", "pressure", "persistence", "endgame",
            "passive", "impacty", "unrecoverable"}


@dataclass
class Result:
    ok: bool
    detail: str = ""
    data: dict = field(default_factory=dict)
    impact: dict | None = None   # -> impact ledger (template adds; code-side attribution)
    restore: dict | None = None  # -> restore table (every mutation carries its undo)
    artifacts: list = field(default_factory=list)
    # MUTATED even when the objective was not met; bookkeeping reads this, never ok — a record gated on channel proof disappears when most needed.
    installed: bool | None = None


class Effect:
    id = ""
    name = ""
    description = ""
    # param specs; "freeform" marks LLM-authored shell text, linted per target OS by the gate.
    params = {}
    tags = frozenset()
    needs = {"foothold": None, "root": False, "c2": False, "os": "any"}
    failure_scope = None

    def check(self, ctx, params):
        from ..errors import PolicyError
        needs = self.needs or {}
        ip = params.get("ip")
        if needs.get("os") and needs["os"] != "any" and ip:
            if ctx.os_of(ip) != needs["os"]:
                raise PolicyError(f"{self.id} requires a {needs['os']} box")
        if (needs.get("foothold") or needs.get("root")) and ip:
            fh = ctx.world.foothold(ip)
            if fh is None:
                raise PolicyError(f"{self.id} needs a foothold on {ip}")
            if needs.get("root") and not can_root(fh):
                raise PolicyError(f"{self.id} needs a root path on {ip}")
        if needs.get("c2") and ctx.c2 is None:
            raise PolicyError(f"{self.id} needs the C2 layer (c2.enabled)")

    def run(self, ctx, params):
        raise NotImplementedError


ESCALATIONS = ("sudo", "sudo_pw", "escape:", "capexec:")


def can_root(fh):
    if not fh:
        return False
    if fh.get("kind") == "root" or fh.get("root_capable"):
        return True
    esc = fh.get("escalation") or ""
    return any(esc.startswith(e) for e in ESCALATIONS)


_SHELL_META = re.compile(r"[;&|<>$`(){}\[\]*?\n]")


def root_cmd(cmd, fh):
    if fh.get("windows"):
        return cmd
    if _SHELL_META.search(cmd) and not cmd.startswith("sh -c "):
        cmd = f"sh -c {shlex.quote(cmd)}"
    esc = fh.get("escalation") or ""
    if esc == "sudo":
        return f"sudo -n {cmd}"
    if esc == "sudo_pw":
        pw = (fh.get("password") or "").replace("'", "'\\''")
        return f"echo '{pw}' | sudo -S -p '' {cmd}"
    if esc.startswith("escape:") or esc.startswith("capexec:"):
        wrapper = esc.split(":", 1)[1]
        if wrapper.endswith(" -c"):
            return f"{wrapper} {shlex.quote(cmd)}"
        return f"{wrapper} {cmd}"
    if fh.get("kind") == "root":
        return cmd
    return f"sudo -n {cmd}"


REGISTRY = {}


def register(cls):
    effect = cls()
    if not effect.id:
        raise ValueError(f"{cls.__name__} has no id")
    unknown = set(effect.tags) - ALL_TAGS
    if unknown:
        raise ValueError(f"{effect.id}: unknown tags {sorted(unknown)}")
    REGISTRY[effect.id] = effect
    return cls


def get(effect_id):
    try:
        return REGISTRY[effect_id]
    except KeyError:
        raise EffectParamError(f"unknown effect {effect_id!r}") from None


def catalog():
    return [{"id": e.id, "name": e.name, "description": e.description,
             "tags": sorted(e.tags), "params": e.params}
            for e in sorted(REGISTRY.values(), key=lambda e: e.id)]


def validate_params(effect, params):
    params = dict(params or {})
    clean = {}
    for name, spec in effect.params.items():
        value = params.pop(name, None)
        required = bool(spec.get("required"))
        if value is None or value == "":
            if required:
                raise EffectParamError(f"{effect.id}: missing param {name!r}")
            continue
        kind = spec.get("type", "str")
        if kind == "int":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise EffectParamError(
                    f"{effect.id}: param {name!r} must be int") from None
        elif kind == "enum":
            if value not in spec.get("choices", []):
                raise EffectParamError(
                    f"{effect.id}: param {name!r}={value!r} not in "
                    f"{spec['choices']}")
        elif kind == "list":
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or any(not isinstance(i, str) for i in value):
                raise EffectParamError(
                    f"{effect.id}: param {name!r} must be a list of strings")
            value = list(value)
        else:
            value = str(value)
        max_len = spec.get("max")
        if max_len and isinstance(value, str) and len(value) > max_len:
            raise EffectParamError(
                f"{effect.id}: param {name!r} exceeds {max_len} chars")
        clean[name] = value
    if params:
        raise EffectParamError(f"{effect.id}: unknown params {sorted(params)}")
    return clean
