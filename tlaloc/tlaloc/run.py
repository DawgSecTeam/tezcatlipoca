"""The loop: one cycle per decision window, deterministic by default."""

import json
import random
import signal
import socket
import threading
import time
from pathlib import Path

from . import decide as decide_mod
from . import report as report_mod
from . import seed as seed_mod
from .c2 import (FakeMythic, FakeSliver, MythicClient, SliverClient,
                 build_server_client)
from .ctx import Ctx
from .effects import execute, get as get_effect, reload_registry
from .errors import (EffectParamError, GuardrailError, PolicyError,
                     RosterError, TlalocError)
from .events import EventLog
from .exec.gate import Gate
from .exec.ssh import SSH
from .state.schema import now_iso
from .intel import load_intel
from .llm import LLM
from .policy import Policy
from .sensors import Sensors
from .state import World

LIVE_HOSTS = ("red01",)

# How many candidate attempts beyond the requested pressure count the loop may
# spend when a target is refused (ssh is our access path) or an effect fails.
# Bounded on purpose: the budget falls through to the next legal target, it does
# not sweep the range.
PRESSURE_FALLTHROUGH = 3


class Loop:
    def __init__(self, ctx, *, policy=None, decider=None, sensors=None, log=None,
                 reports_dir=None, sleeper=None):
        self.ctx = ctx
        self.world = ctx.world
        self.log = log or ctx.log
        self.sensors = sensors if sensors is not None else ctx.sensors
        self.policy = policy or Policy(ctx.cfg, self.world, ctx.intel,
                                      sensors=self.sensors, rng=ctx.rng)
        ctx.policy = self.policy
        self.decider = decider or ctx.decider
        self.reports_dir = reports_dir
        self._stop = threading.Event()
        # injectable so a smoke test skips the 4-min window; wait() wakes promptly on SIGTERM
        self._sleeper = sleeper or self._stop.wait
        self.cycle = 0
        self.errors = 0
        self.unreachable = 0
        self.recent = []
        self.records = []
        self.blue_hunting = False

    def guard_host(self):
        run = self.ctx.cfg["run"]
        if self.ctx.dry_run or not run.get("host_guard", True):
            return True
        host = socket.gethostname()
        if any(live in host for live in LIVE_HOSTS):
            return True
        raise TlalocError(
            f"refusing to run the live loop on {host!r} — the red VM is "
            f"{'/'.join(LIVE_HOSTS)} (set run.host_guard: false to override, or use "
            "--dry-run)")

    def verify_artifacts(self):
        """Loop-internal re-plant trigger only; the engine's red-verdict is the authoritative scoring proof."""
        verify_every = int(self.ctx.cfg["run"].get("verify_every_n_cycles", 3))
        if verify_every and self.cycle % verify_every != 0:
            return
        dead = set(self.world.dead_artifacts())
        for artifact in self.world.artifacts():
            check = artifact.get("check_cmd")
            ip = artifact.get("ip")
            fh = self.world.foothold(ip)
            if not check or not fh:
                continue
            key = _artifact_key(artifact)
            # not an effect, but still a command on a team box: same gate primitives.
            # Kill switch/target halt the run; a lint rejection only skips this artifact.
            self.ctx.gate.check_kill_switch()
            self.ctx.gate.ensure_target(ip)
            try:
                self.ctx.gate.ensure_command(check, self.ctx.os_of(ip) or "linux")
            except GuardrailError as exc:
                # Use artifact_kind because `kind` is emit()'s positional argument.
                self.log.emit("artifact_check_rejected", ip=ip,
                              artifact_kind=artifact.get("kind"), error=str(exc))
                continue
            try:
                rc, out, _ = self.ctx.ssh.ssh(ip, fh["user"], fh.get("password") or "",
                                              check, timeout=25, windows=fh.get("windows"),
                                              key_path=fh.get("key_path"))
            except TlalocError:
                continue                      # unreachable is not evidence of removal
            alive = rc == 0 and "inactive" not in (out or "")
            if alive:
                dead.discard(key)
                self.world.artifact_ok(_artifact_index(self.world, artifact))
            elif key not in dead:
                dead.add(key)
                self.log.emit("artifact_dead", ip=ip,
                              artifact_kind=artifact.get("kind"), check=check)
        self.world.set_dead_artifacts(dead)

    def step(self):
        self.cycle += 1
        self.world.reload()
        self.ctx.gate.check_kill_switch()

        if self.sensors is not None:
            _, counts, restores = self.sensors.observe()
            self.policy.update_counts(counts)
            for event in restores:
                self.recent.append(f"blue_restore {event.get('service')} "
                                   f"{event.get('team')}")
        if self.ctx.c2 is not None:
            try:
                for box, record in self.ctx.c2.callbacks().items():
                    if record.get("seen_at"):
                        self.world.note_callback(
                            box, time.strftime("%Y-%m-%dT%H:%M:%S",
                                               time.gmtime(float(record["seen_at"]))),
                            agent=record.get("agent"),
                            external_id=record.get("external_id"))
            except TlalocError as exc:
                self.log.emit("c2_poll_error", error=str(exc))

        self.verify_artifacts()

        candidates = self.policy.candidates(self.ctx)
        include_blue = (self.ctx.cfg["sensors"].get("blue_hunting_every_n_cycles") and
                        self.cycle % int(self.ctx.cfg["sensors"]
                                         ["blue_hunting_every_n_cycles"]) == 0)
        # the digest size is derived from the question bundle's cost inside Decider.compose()
        decision = self.decider.next_effect(self.cycle, None, candidates, ctx=self.ctx,
                                           recent=self.recent[-24:],
                                           include_blue_check=bool(include_blue))
        digest = ((decision.bundle or {}).get("state")
                  or self.policy.frame(self.ctx, candidates, recent=self.recent[-24:]))

        if include_blue:
            blued = self.decider.noul("blue_hunting", digest,
                                      "Is blue actively hunting and evicting us right "
                                      "now (restores, logins, firewall changes)?",
                                      cycle=self.cycle)
            self.blue_hunting = bool(blued.answer)
            if self.blue_hunting:
                self.recent.append("blue_hunting yes")

        executed = []
        self.policy._cycle_impacts = set()
        if decision.chosen is not None:
            executed.append(self._run_candidate(decision, source=decision.source))
            # Fall back to the next candidate if the chosen pick is refused.
            if executed[-1] is None:
                for fallback in candidates:
                    if fallback is decision.chosen:
                        continue
                    result = self._run_candidate(decision, source="deterministic",
                                                 candidate=fallback)
                    if result is not None:
                        executed.append(result)
                        break

        # escalation re-derives the mode of an already-legal candidate — never invents an effect
        escalate = self.decider.noul("escalate_now", digest,
                                     "Escalate to a stronger/unrecoverable mechanism "
                                     "this cycle?", cycle=self.cycle)
        if escalate.answer:
            stronger = self._stronger_impact(decision, candidates, escalate.source)
            if stronger is not None:
                executed.append(self._run_candidate(stronger, source=escalate.source))

        budget = self.decider.pressure_count(digest, cycle=self.cycle)
        # The score answer is the model's tempo, but red's own concurrent-down cap
        # is deterministic: if the cycle's pick plus this budget cannot reach it,
        # the cap is never tested and the board never shows the pressure.
        wanted = max(int(budget.answer or 0),
                     self.policy.pressure_floor((decision.chosen or {}).get("effect")))
        landed = 0
        # The budget is a target, not an allocation. A candidate the guardrails
        # refuse — ssh is our own access path — must not absorb it: fall through
        # to the next legal target, or a range with a live red team records zero
        # impacts while the budget goes unused.
        for extra in self._extra_pressure(wanted, candidates, decision):
            result = self._run_candidate(extra, source="deterministic")
            executed.append(result)
            if result and result.get("ok"):
                landed += 1
                if landed >= wanted:
                    break

        self._update_world(executed, decision, digest)
        self.decider.record(self.cycle, executed=[e for e in executed if e])
        # the report's decision-log section reads records; an empty one silently drops it
        self.records.append({
            "cycle": self.cycle,
            "kind": "decision_result",
            "source": decision.source,
            "chosen": (decision.chosen or {}).get("id"),
            "top_prob": round(decision.top_prob, 3),
            "executed": [e["id"] for e in executed if e],
            "outcomes": [{"id": e["id"], "ok": e.get("ok"),
                          "detail": (e.get("detail") or "")[:240]}
                         for e in executed if e],
        })
        return {"cycle": self.cycle, "decision": decision, "executed": executed,
                "digest": digest, "candidates": len(candidates)}

    def _update_world(self, executed, decision, digest):
        """Persist what the last cycle actually proved about access."""
        for entry in executed:
            if not entry:
                continue
            params = entry.get("params") or {}
            ip = params.get("ip")
            if not ip:
                continue
            detail = str(entry.get("detail") or "")
            access = entry.get("access")
            if ("TransportError" in detail or "Bad authentication" in detail
                    or "authentication" in detail.lower()):
                access, ok = "ssh", False
            else:
                ok = bool(entry.get("ok"))
            if access:
                self.ctx.world.note_access(ip, access, ok, detail)
        if self.ctx.c2 is not None:
            try:
                fresh = self.ctx.c2.fresh_callbacks()
            except AttributeError:
                fresh = self.ctx.c2.callbacks()
            for fh in self.ctx.world.footholds():
                box = self.ctx.intel.box_by_ip(fh["ip"]) or {}
                box_id = f"{box.get('box')}-{box.get('identifier')}"
                if box_id in fresh:
                    self.ctx.world.note_access(fh["ip"], "c2", True,
                                               "fresh C2 callback")
        self.ctx.world.meta["last_cycle"] = {
            "cycle": self.cycle, "at": now_iso(),
            "results": [{"id": e.get("id"), "ok": e.get("ok"),
                         "access": e.get("access"),
                         "detail": (e.get("detail") or "")[:300]}
                        for e in executed if e],
        }
        used = list(self.ctx.world.meta.get("tactics_used") or [])
        for entry in executed:
            effect = entry.get("effect") if entry else None
            if effect and entry.get("ok") and effect not in used:
                used.append(effect)
        self.ctx.world.meta["tactics_used"] = used
        self.ctx.world.save()
        # A transport failure is an access decision, not another identical takedown.
        for entry in executed:
            if not entry:
                continue
            params = entry.get("params") or {}
            ip = params.get("ip")
            if not ip:
                continue
            text = str(entry.get("detail") or "")
            if ("TransportError" in text or "Bad authentication" in text):
                methods = self.ctx.policy.access_methods(ip)
                if "c2" in methods:
                    chosen = self.ctx.decider.access_method(
                        digest, ip, methods, default="c2", cycle=self.cycle)
                    if chosen.answer in methods:
                        self.ctx.world.set_preferred_access(ip, chosen.answer)

    def _run_candidate(self, decision, source, candidate=None):
        candidate = decision.chosen if candidate is None else candidate
        if candidate is None:
            return None
        try:
            self.policy.validate(candidate, self.ctx)
        except PolicyError as exc:
            self.log.emit("candidate_rejected", cycle=self.cycle,
                          candidate=candidate.get("id"), reason=str(exc))
            return None
        try:
            result = execute(candidate["effect"], candidate["params"], self.ctx,
                             source=source, cycle=self.cycle)
        except EffectParamError as exc:
            # unregistered effect id: a failed candidate, NOT a cycle error —
            # one missing module must not burn the breaker's error budget
            self.log.emit("candidate_unavailable", cycle=self.cycle,
                          candidate=candidate.get("id"), error=str(exc))
            self.recent.append(f"{candidate['effect']} unavailable")
            return {"id": candidate["id"], "effect": candidate["effect"],
                    "params": candidate["params"], "ok": False,
                    "access": candidate["params"].get("access"),
                    "detail": f"unavailable: {exc}"}
        self.recent.append(_short(candidate["effect"], candidate["params"], result))
        if result.ok and candidate["effect"] in ("takedown", "block_port"):
            p = candidate.get("params") or {}
            self.policy.note_cycle_impact(
                p.get("ip"), p.get("service") or str(p.get("port") or ""))
        return {"id": candidate["id"], "effect": candidate["effect"],
                "params": candidate["params"], "ok": result.ok,
                "access": (result.data or {}).get("access")
                          or candidate["params"].get("access"),
                "detail": result.detail}

    def _stronger_impact(self, decision, candidates, source):
        strongest = self.policy.strongest_impact_mode()
        if not strongest:
            return None
        picked = (decision.chosen or {}).get("id")
        for candidate in candidates:
            if candidate["effect"] != "takedown":
                continue
            if candidate["id"] == picked and candidate["params"].get("mode") == strongest:
                return None
            updated = dict(candidate)
            updated["params"] = {**candidate["params"], "mode": strongest}
            updated["id"] = candidate["id"].replace(
                str(candidate["params"].get("mode")), strongest)
            return type(decision)(decision.question, updated["id"],
                                  source=source, chosen=updated,
                                  note=f"escalate_now -> {strongest}")
        return None

    def _extra_pressure(self, count, candidates, decision):
        """The pressure-budget candidates, in order, best first.

        Returns MORE than `count` when the list allows it: the caller executes
        them until `count` actually land, so a refused target (ssh is our own
        access path) cannot consume the whole budget. The extra attempts are
        bounded — never a sweep of the whole candidate list.
        """
        if count <= 0:
            return []
        taken = (decision.chosen or {}).get("id")
        ceiling = count + PRESSURE_FALLTHROUGH
        out = []
        # Breadth first: within one cycle the pressure budget takes one service per
        # BOX before it takes a second from any box, so a single box cannot absorb
        # the cycle and blue has to split its attention.
        seen_ips = set()
        first, rest = [], []
        for candidate in candidates:
            if candidate["effect"] not in ("takedown", "block_port"):
                first.append(candidate)
                continue
            ip = candidate["params"].get("ip")
            if ip in seen_ips:
                rest.append(candidate)
                continue
            seen_ips.add(ip)
            first.append(candidate)
        for candidate in first + rest:
            if len(out) >= ceiling:
                break
            if candidate["effect"] not in ("takedown", "block_port"):
                continue
            if candidate["id"] == taken:
                continue
            try:
                self.policy.validate(candidate, self.ctx)
                # validate() knows the ROE, not the effect's own refusals (ssh is
                # our access path, a box already failed twice); preflight the real
                # check so a refused candidate cannot absorb the budget.
                get_effect(candidate["effect"]).check(self.ctx, candidate["params"])
            except PolicyError as exc:
                self.log.emit("pressure_candidate_rejected", cycle=self.cycle,
                              candidate=candidate["id"], reason=str(exc))
                self.recent.append(f"pressure skip {candidate['id']}: {exc}")
                continue
            holder = type(decision)("next_effect", candidate["id"],
                                    source="deterministic", chosen=candidate,
                                    note=f"pressure budget ({count})")
            out.append(holder)
        return out

    def c2_probe(self):
        """One benign C2 task per foothold: proves the channel beyond its callback and
        gives the event an immediate successful action instead of a T+0 stall."""
        if self.ctx.c2 is None or self.ctx.dry_run:
            return
        for fh in self.world.footholds():
            ip = fh["ip"]
            try:
                result = execute("task_channel",
                                 {"ip": ip,
                                  "command": "whoami" if self.ctx.is_windows(ip) else "id",
                                  "goal": "C2 channel check"},
                                 self.ctx, source="seed")
            except Exception as exc:
                self.log.emit("c2_probe_error", ip=ip,
                              error=f"{type(exc).__name__}: {exc}")
                continue
            self.log.emit("c2_probe", ip=ip, ok=result.ok,
                          detail=(result.detail or "")[:200])

    def run(self, *, max_cycles=None):
        self.guard_host()
        started = time.time()
        self.log.emit("run_start", comp=self.ctx.comp, cycle_max=max_cycles,
                      dry_run=self.ctx.dry_run,
                      mode=self.ctx.cfg["red"].get("assume_breach"))
        self.world.ensure_event_start()

        if (self.ctx.cfg["red"].get("assume_breach", "full") != "off"
                and not self.world.seed_done()):
            seeded = seed_mod.seed_range(self.ctx, dry_run=self.ctx.dry_run)
            self.log.emit("seed", mode=seeded.get("mode"),
                          boxes=len(seeded.get("boxes") or {}),
                          steps=seeded.get("steps"))

        prev_handlers = {}
        if threading.current_thread() is threading.main_thread():
            def _on_signal(_signum, _frame):
                self._stop.set()
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)

        try:
            self.c2_probe()
            while True:
                if self._stop.is_set():
                    self.log.emit("event_end", cycle=self.cycle, reason="signal")
                    break
                if max_cycles is not None and self.cycle >= max_cycles:
                    break
                if self.policy.event_over():
                    self.log.emit("event_end", cycle=self.cycle)
                    break
                try:
                    outcome = self.step()
                    self.errors = 0
                except GuardrailError:
                    self.log.emit("guardrail_halt", cycle=self.cycle)
                    raise
                except Exception as exc:                 # a cycle bug must not kill the run
                    self.errors += 1
                    self.log.error("cycle", exc)
                    if self.errors >= int(self.ctx.cfg["run"]["error_halt_after"]):
                        self.log.emit("halt_after_errors", cycle=self.cycle,
                                      errors=self.errors)
                        break
                    self._sleeper(self._sleep_seconds())
                    continue
                if self._range_unreachable():
                    self.unreachable += 1
                    if self.unreachable >= int(self.ctx.cfg["limits"]["unreachable_halt_after"]):
                        self.log.emit("halt_range_unreachable", cycle=self.cycle)
                        break
                else:
                    self.unreachable = 0
                if max_cycles is not None and self.cycle >= max_cycles:
                    break
                if self._stop.is_set():
                    self.log.emit("event_end", cycle=self.cycle, reason="signal")
                    break
                if self.policy.event_over():
                    break
                self._sleeper(self._sleep_seconds())

            paths = report_mod.write_artifacts(
                self.reports_dir or self.ctx.cfg["run"]["state_dir"], self.world,
                policy=self.policy, sensors=self.sensors, decisions=self.records,
                out_dir=self.reports_dir, c2=self.ctx.c2,
                comp_dir=self.ctx.cfg["run"].get("comp_dir"))
            self.log.emit("run_end", cycle=self.cycle,
                          duration_s=round(time.time() - started, 1), reports=paths)
            return {"cycles": self.cycle, "reports": paths,
                    "stopped": self._stop.is_set(),
                    "summary": report_mod.summarize(self.world, self.policy, self.sensors)}
        finally:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)

    def _sleep_seconds(self):
        run = self.ctx.cfg["run"]
        if self.policy.teardown_active():
            base = float(run.get("endgame_cycle_min", 1.0)) * 60
        else:
            base = float(run.get("decision_window_min", 4)) * 60
        jitter = float(run.get("jitter_pct", 15)) / 100.0
        rng = self.ctx.rng or random
        return max(base * (1 + rng.uniform(-jitter, jitter)), 5)

    def _range_unreachable(self):
        if self.sensors is None or not self.sensors.enabled:
            return False
        return not self.world.footholds() and not self.sensors.fresh()


def _artifact_key(artifact):
    from .state.world import artifact_key
    return artifact_key(artifact)


def _artifact_index(world, artifact):
    for index, candidate in enumerate(world.artifacts()):
        if candidate is artifact:
            return index
    return 0


def _short(effect, params, result):
    target = params.get("ip") or ""
    what = params.get("service") or params.get("family") or params.get("port") or ""
    return f"{effect} {what}@{target} {'ok' if result.ok else 'fail'}"[:60]


def _validate_roster(gate, intel):
    """Refuse a roster whose targets the gate can never allow, once and visibly.

    A comp-authored boxes.json `ip` outside the ROE scope used to raise GuardrailError
    from the first effect: the unit's Restart=on-failure restarted the agent forever.
    The targeting gate still holds loudly, but as a single abort (exit 3) instead.
    """
    problems = []
    for box in intel.boxes():
        ip = box.get("ip")
        try:
            gate.ensure_target(ip)
        except (GuardrailError, ValueError) as exc:
            problems.append(f"{box.get('box')} ({ip}): {exc}")
    if problems:
        raise RosterError("intel roster carries target(s) the gate can never allow — "
                          + "; ".join(problems))


def build_context(cfg, *, comp_dir=None, dry_run=None, clef=None, llm=None, c2=None,
                  sensors=None, ssh=None, rng=None, decider=None):
    """The CLI's one Ctx construction path; tests use helpers.make_ctx."""
    reload_registry()
    comp_dir = comp_dir or cfg["run"].get("comp_dir") or "."
    cfg["run"]["comp_dir"] = str(Path(comp_dir).resolve())
    state_dir = Path(cfg["run"]["state_dir"])
    state_dir.mkdir(parents=True, exist_ok=True)

    intel = load_intel(comp_dir)
    world = World(state_dir, comp=cfg["run"].get("comp") or "")
    log = EventLog(state_dir)
    gate = Gate(cfg, intel.subnets())
    _validate_roster(gate, intel)
    transport = ssh or SSH(cfg, state_dir)

    c2_client = c2
    engine = str(cfg["c2"].get("engine") or "sliver").lower()
    if c2_client is None and cfg["c2"].get("enabled"):
        dry = dry_run if dry_run is not None else cfg["run"]["dry_run"]
        if dry:
            c2_client = FakeSliver() if engine == "sliver" else FakeMythic()
        else:
            c2_client = (SliverClient(cfg, log=log) if engine == "sliver"
                         else MythicClient(cfg, log=log))
    sensors_client = sensors
    if sensors_client is None:
        sensors_client = Sensors(cfg, intel, world=world, log=log)

    ctx = Ctx(cfg=cfg, world=world, log=log, intel=intel, gate=gate,
              ssh=transport, c2=c2_client, sensors=sensors_client,
              dry_run=bool(cfg["run"]["dry_run"] if dry_run is None else dry_run),
              comp=cfg["run"].get("comp") or "", rng=rng or random.Random())
    # Parallel c2-prep: the main client keeps the listeners/seed; each extra
    # client talks to its own build-only Sliver server (separate HOME/port).
    ctx.c2_builders = [c2_client] if c2_client is not None else []
    if c2_client is not None and c2 is None and engine == "sliver":
        for spec in cfg["c2"].get("build_servers") or []:
            ctx.c2_builders.append(build_server_client(cfg, spec, log=log))
    policy = Policy(cfg, world, intel, sensors=sensors_client, rng=ctx.rng)
    ctx.policy = policy
    decider = decider or decide_mod.Decider(cfg, world, log, clef=clef,
                                            llm=llm or LLM(cfg, log=log),
                                            policy=policy)
    ctx.decider = decider
    ctx.payload_manifest = None
    return ctx, policy, decider


def run_event(cfg, *, comp_dir=None, max_cycles=None, clef=None, llm=None, c2=None,
              sensors=None, ssh=None, decider=None):
    ctx, policy, _ = build_context(cfg, comp_dir=comp_dir, clef=clef, llm=llm, c2=c2,
                                   sensors=sensors, ssh=ssh, decider=decider)
    loop = Loop(ctx, policy=policy, decider=ctx.decider, sensors=ctx.sensors)
    return loop.run(max_cycles=max_cycles)


def status(cfg, comp_dir=None, *, context=None):
    ctx, policy, _ = context or build_context(cfg, comp_dir=comp_dir, clef=None,
                                             llm=None, c2=None, sensors=None)
    from .effects import catalog
    return {
        "comp": ctx.comp,
        "state_dir": str(ctx.cfg["run"]["state_dir"]),
        "config": {k: ctx.cfg[k] for k in ("red", "clef", "c2", "sensors", "naming")
                   if k in ctx.cfg},
        "world": report_mod.summarize(ctx.world, policy, ctx.sensors),
        "intel": {"source": ctx.intel.source_name, "teams": ctx.intel.teams(),
                  "boxes": len(ctx.intel.boxes())},
        "sensors": (ctx.sensors.status() if ctx.sensors is not None else None),
        "c2": (ctx.c2.operation() if ctx.c2 is not None else None),
        "effects": [e["id"] for e in catalog()],
        "candidates": [c["id"] for c in policy.candidates(ctx)],
    }
