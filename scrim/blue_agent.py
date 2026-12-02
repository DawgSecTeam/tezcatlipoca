import contextlib
import json
import shlex
import shutil
import os
import re
import socket
import signal
import subprocess
import time
from pathlib import Path

from scrim import blue_helpers
from scrim import blue_prompt
from scrim import core
from scrim import endpoints
from scrim import llm_endpoints
from scrim import inject_sync
from scrim import quotient_api
from scrim import test_folder
from scrim.core import log


LOCAL_BLUE_CTX = 60000
# A cycle is watched in short slices so the event deadline can abort it: a cycle that ignored stop
# for the rest of its CYCLE_TIMEOUT would keep the driver alive past the supervisor's window.
CYCLE_POLL_SEC = 1.0


def local_endpoint_n_ctx(base_url, timeout=5):
    import urllib.request
    root = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    try:
        with urllib.request.urlopen(f"{root}/props", timeout=timeout) as r:
            props = json.load(r)
        return int((props.get("default_generation_settings") or {}).get("n_ctx")
                   or props.get("n_ctx"))
    except (OSError, ValueError, TypeError):
        return None


# opencode's own prompt is ~20k tokens: advertising more context than the endpoint really
# has makes opencode self-compact fatally. Unreadable /props only warns.
def assert_local_ctx(base_url):
    n_ctx = local_endpoint_n_ctx(base_url)
    if n_ctx is None:
        log(f"WARNING: could not read n_ctx from {base_url}/props — "
            f"assuming it holds the advertised {LOCAL_BLUE_CTX}")
    elif n_ctx < LOCAL_BLUE_CTX:
        raise SystemExit(f"local blue endpoint {base_url} has n_ctx={n_ctx}, below the "
                         f"advertised {LOCAL_BLUE_CTX} — restart llama.cpp with a larger -c")


def credlist_literal(box_creds):
    """`CREDLIST=(...)` for scrim.env: a bash array of quoted "user:password" pairs.

    A bash ARRAY — the helpers iterate "${CREDLIST[@]}", and ";"-separated entries inside `( )`
    are a syntax error that breaks every helper at `source ./scrim.env`.
    """
    return "(" + " ".join(shlex.quote(f"{u}:{pw}") for u, pw in box_creds.items()) + ")"


def assert_model_served(base_url, model):
    """Refuse a model id the endpoint does not advertise.

    A backend name sent to the gateway (`k2-horizon-7b` vs the group `k2`) staged fine and
    then every blue cycle died rc=1 `Invalid model name` — an empty room discovered after T0.
    A transient read failure only warns: the cycles will surface it.
    """
    import json
    import urllib.request
    request = urllib.request.Request(f"{base_url.rstrip('/')}/models",
                                     headers={"User-Agent": "tezcatlipoca-scrim/1.0"})
    key = endpoints.api_key(base_url)   # raises when a PUBLIC entry's key is missing
    if key and key != "local":
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            ids = {m.get("id") for m in (json.load(response).get("data") or [])}
    except (OSError, ValueError) as exc:
        log(f"WARNING: could not read {base_url}/models ({exc}) — model id unchecked")
        return
    if ids and model not in ids:
        raise SystemExit(
            f"blue model {model!r} is not served by {base_url} (served: {', '.join(sorted(ids))}) "
            "— pass the endpoint's own model id (a gateway groups models under its own names)")


def preflight_blue_models(args):
    """Refuse a model id the endpoint does not serve, before any blue workdir exists."""
    seen = set()
    for n in range(1, args.teams + 1):
        base_url, blue_model = endpoints.blue_ep(args, n)
        pair = (base_url, blue_model)
        if pair not in seen:
            assert_model_served(base_url, blue_model)
            seen.add(pair)


# The blue kit real CDE defenders carry: configured via knobs.blue_kit_repo / TEZ_BLUE_KIT_REPO.
# blue-kit/ (the engine's vendored subset) stages regardless — the clone is additive, and
# a dead or unconfigured git host degrades cleanly to the vendored kit.
QUETZALCOATL_REPO = ""


def _stage_quetzalcoatl(wd):
    from estate import config as estate_config
    dest = Path(wd) / "quetzalcoatl"
    if dest.exists():
        return True          # resume: the kit was staged by an earlier pass
    url = (os.environ.get("TEZ_BLUE_KIT_REPO")
           or estate_config.active().knobs.blue_kit_repo
           or QUETZALCOATL_REPO)
    if not url:
        return False
    r = subprocess.run(["git", "clone", "--quiet", "--depth", "1", url, str(dest)],
                       capture_output=True, timeout=300, check=False)
    if r.returncode != 0:
        log(f"WARNING: quetzalcoatl clone failed ({r.stderr.decode(errors='ignore')[-160:]}) "
            "— blue keeps the vendored blue-kit only")
        return False
    return True


def _stage_agent_key(wd, creds):
    """A private copy of the deploy key inside the workdir.

    The sandbox hides the estate, so KEY_PATH must not point outside the workdir; it also
    broke when that worktree was removed (live: scrim.env carried another run's key).
    """
    key_copy = Path(wd) / ".scrim-key"
    src = Path(creds["KEY_PATH"])
    if src.resolve() != key_copy.resolve():
        shutil.copyfile(src, key_copy)
    key_copy.chmod(0o600)
    return key_copy


def stage_blues(args, comp, run_dir, creds, t0):
    log(f"blue endpoint: {llm_endpoints.describe(args.blue_base_url)}")
    endpoints.api_key(args.blue_base_url)     # public entries raise when their key is missing
    for n in range(1, args.teams + 1):
        base_url, blue_model = endpoints.blue_ep(args, n)
        local_blue = core.is_local_endpoint(base_url)
        if local_blue:
            assert_local_ctx(base_url)
        wd = run_dir / f"blue-team{n}"
        wd.mkdir(parents=True, exist_ok=True)
        (wd / "submissions").mkdir(exist_ok=True)
        key_copy = _stage_agent_key(wd, creds)
        # Keep the team cookie jar inside the workdir: bwrap masks the run dir, so a jar
        # under run_dir/.jars would break qlogin, myscore, score.py, and submit-inject.
        jar_copy = Path(wd) / ".quotient.jar"
        jar_copy.touch(exist_ok=True)
        jar_copy.chmod(0o600)
        tid = creds[f"TEAM{n}_ID"]
        state = core.read_state(comp)
        credlist = credlist_literal(state.get("box_creds") or {})
        (wd / "scrim.env").write_text(
            f"ENGINE_IP={creds['ENGINE_IP']}\nMY_TEAM=team{n}\nMY_PW={creds[f'TEAM{n}_PW']}\n"
            f"MY_TID={tid}\nBOX_PW={creds['BOX_PW']}\nINJECT_PW={creds['INJECT_PW']}\n"
            f"KEY_PATH={key_copy}\nVM_USER={creds['VM_USER']}\nBOX_USER={creds['BOX_USER']}\n"
            f"JAR={jar_copy}\n"
            f"CREDLIST={credlist}\n")
        os.chmod(wd / "scrim.env", 0o600)
        for helper, body in (("mybox", blue_helpers.mybox_script(comp)), ("scorch", blue_helpers.scorch_script(comp)),
                             ("qlogin", blue_helpers.QLOGIN), ("score.py", blue_helpers.SCORE_PY), ("myscore", blue_helpers.MYSCORE),
                             ("submit-inject", blue_helpers.SUBMIT_INJECT)):
            p = wd / helper
            p.write_text(body)
            p.chmod(0o755)
        core.shutil_copy(comp / "packet.md", wd / "packet.md")
        # The competition's hardening kit, staged into every workdir: blue gets the tools
        # the estate's own operators run. The kit lives in the engine tree (blue-kit/),
        # not the comp dir, so one checkout ships one toolkit to every comp.
        kit_src = Path(core.REPO) / "blue-kit"
        if kit_src.is_dir():
            core.shutil_copytree(kit_src, wd / "blue-kit")
            log(f"blue-kit staged into blue-team{n}")
        if _stage_quetzalcoatl(wd):
            log(f"quetzalcoatl staged into blue-team{n}")
        (wd / "LOG.md").write_text(
            f"# Blue team {n} — defense log\n"
            "# Your after-action report goes in REPORT.md (an operator reads it afterwards)\n")
        if not (wd / "NOTEBOOK.md").exists():
            (wd / "NOTEBOOK.md").write_text(blue_helpers.NOTEBOOK_TEMPLATE.format(n=n))
        key_env = endpoints.key_env_name(base_url)
        (wd / "opencode.jsonc").write_text(
            blue_helpers.OPENCODE_PROJECT_CFG
            .replace("{PROVIDER_KEY}", endpoints.provider_key(base_url))
            .replace("{BASE_URL}", base_url)
            # a public entry names its own key env; only an operator-side endpoint gets
            # the literal "local" (llama.cpp ignores the header entirely)
            .replace("{API_KEY_FIELD}", ("{env:%s}" % key_env) if key_env else "local")
            .replace("{MODEL_ID}", blue_model)
            .replace("{CTX}", str(LOCAL_BLUE_CTX) if local_blue else "120000")
            .replace("{OUT}", "4000" if local_blue else "16000")
            .replace("{EFFORT}", "" if local_blue else endpoints.effort_json(args.reasoning_effort)))
        log(f"blue workdir team{n} ready ({blue_model} @ {base_url})")
    # Blue's identity and where its deliverables live, recorded while the workdirs are made:
    # teardown must not have to guess workdir names to collect them (INV5).
    test_folder.record_blue_agents(args, run_dir)


class CycleTimeout(subprocess.TimeoutExpired):
    """A cycle cut by its own cap, or one the event window cut; only the cap gates."""

    def __init__(self, cmd, timeout, reason):
        super().__init__(cmd, timeout)
        self.reason = reason


SANDBOX_ENV = "TEZ_BLUE_SANDBOX"


def _data_root(*paths):
    """The estate data root (the ancestor every run lives under), when the tree is one."""
    for raw in paths:
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        for anc in resolved.parents:
            if anc.name == "runs":
                return anc.parent
    return None


def _sandbox_etc_ssh(wd):
    """An /etc/ssh overlay the sandbox can read as root.

    Inside bwrap's user namespace a host file owned by uid 0 appears as `nobody`, and ssh
    refuses to read a config it does not see as root-owned ("Bad owner or permissions on
    /etc/ssh/ssh_config.d/…") — which made every mybox/scorch login fail while the sandbox
    was otherwise fine (live: run-166a1729-run3, four cycles lost to it). Files WE create
    are owned by the invoking uid, which maps to 0 inside with `--uid 0`, so ssh sees a
    root-owned config. `ssh_config.d` is left empty: its host helper only affects ssh://
    URIs, and the host's include is the file that failed the ownership check.
    """
    etc = Path(wd) / ".sandbox" / "etc-ssh"
    (etc / "ssh_config.d").mkdir(parents=True, exist_ok=True)
    config = etc / "ssh_config"
    if not config.exists():
        try:
            config.write_text(Path("/etc/ssh/ssh_config").read_text())
        except OSError:
            config.write_text("Host *\n")
    return etc


def sandbox_argv(wd, run_dir):
    """bwrap prefix that leaves the cycle its own workdir and nothing else of the estate.

    A blue cycle is a shell an unattended model authors; unsandboxed it can read the
    operator's estate whole. It did: run-c5625d98-run11's team 1 read other runs'
    proxmox keys while its jumphost was failing and authenticated to the engine with one.
    Network stays shared — the cycle needs the LLM and the engine — but the data root,
    the operator's SSH material and the red state dir are masked, and the workdir is
    bound back read/write over the mask.
    """
    if os.environ.get(SANDBOX_ENV) == "0":
        return []
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError(
            f"{SANDBOX_ENV} is not '0' but bwrap is not on PATH — refusing to run a blue "
            "cycle unsandboxed (install bubblewrap, or set " f"{SANDBOX_ENV}=0 deliberately)")
    home = Path.home().resolve()
    wd_resolved = Path(wd).resolve()
    # Mask the entire operator $HOME (hiding ~/dev, ~/tez-dashboard-data, ~/tez-run-archive,
    # ~/.ssh, ~/.tezcatlipoca, etc.), plus any estate root living outside $HOME.
    masks = [home]
    root = _data_root(run_dir, core.REPO)
    extras = [root] if root is not None else [Path(run_dir).parent, Path(core.REPO), Path(core.REPO).parent]
    for path in extras:
        try:
            resolved = Path(path).resolve()
        except OSError:
            resolved = Path(path)
        if resolved != home and home not in resolved.parents:
            masks.append(resolved)
    # --uid 0: our uid maps to root inside, so files we own read as root-owned (ssh's
    # config check) and the agent's own writes stay ours outside.
    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--uid", "0", "--gid", "0",
            "--ro-bind", str(_sandbox_etc_ssh(wd)), "/etc/ssh"]
    for mask in dict.fromkeys(masks):
        if Path(mask) == wd_resolved:
            continue
        argv += ["--tmpfs", str(mask)]
    # Re-expose only the opencode binary directory read-only when it lives inside $HOME.
    opencode_bin = shutil.which("opencode")
    if opencode_bin:
        bin_dir = Path(opencode_bin).resolve().parent
        if bin_dir == home or home in bin_dir.parents:
            argv += ["--ro-bind", str(bin_dir), str(bin_dir)]
    return argv + ["--bind", str(wd), str(wd), "--die-with-parent", "--"]


def _opencode_run(args, prompt, wd, env, stop=None, ep=None, cap=None):
    m = re.search(r"team(\d+)$", wd.name)
    n_team = int(m.group(1)) if m else 1
    # ep lets the red operator reuse this runner with the RED model on the same gateway
    base_url, blue_model = ep or endpoints.blue_ep(args, n_team)
    # subprocess cwd= does not update $PWD and opencode resolves its project (and thus
    # the per-workdir opencode.jsonc defining the scrim-llm provider) from $PWD; it also
    # needs a shell parent to survive — see docs/scrim-harness.md.
    child_env = {**env, "PWD": str(wd), "CYCLE_PROMPT": prompt}
    run_dir = getattr(args, "run_dir", None) or wd.parent
    argv = sandbox_argv(wd, run_dir) + [
        "bash", "-c",
        "exec opencode run -m "
        f"{endpoints.provider_key(base_url)}/{blue_model} --auto \"$CYCLE_PROMPT\""]
    proc = subprocess.Popen(argv,
                            cwd=wd, env=child_env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    cap = cap or getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT
    deadline = time.time() + cap
    reason = "cap"
    while True:
        try:
            out, err = proc.communicate(
                timeout=min(CYCLE_POLL_SEC, max(0.05, deadline - time.time())))
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            # a retried communicate loses no output (documented Popen behavior); the cycle
            # ends on its own budget OR on the event deadline, whichever comes first
            if time.time() >= deadline or (stop is not None and stop.is_set()):
                if stop is not None and stop.is_set():
                    reason = "window"
                elif cap != (getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT):
                    reason = "inject"
                else:
                    reason = "cap"
                break
    # opencode leaves a server grandchild holding the pipes; killing only the direct child made
    # subprocess.run block for that grandchild's lifetime. bash is the session leader
    # (start_new_session), so killpg takes the whole tree.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    # ...but opencode's managed `serve --service` grandchild starts its OWN session, so killpg
    # leaves it squatting the cycle's port AND holding the cycle's stdout pipe. Reap it BEFORE
    # draining: communicate() otherwise blocks until that grandchild dies on its own idle timer
    # (~16 min observed, run-43b9011b) — the cycle's cap is 6 min, so every cycle overran the
    # event by a quarter hour and blue managed a handful of cycles instead of twenty.
    # HOME is per-cycle and unique, so it identifies it.
    _reap_managed_servers(child_env.get("HOME", ""), wd)
    out, err = proc.communicate()
    try:
        (wd / "cycles").mkdir(exist_ok=True)
        (wd / "cycles" / "last-timeout.partial.log").write_text(
            re.sub(r"\x1b\[[0-9;]*m", "", (out or "") + (err or ""))[-4000:])
    except OSError:
        pass
    raise CycleTimeout(proc.args, cap, reason)


def _reap_managed_servers(home, wd=None):
    """SIGKILL leftover `opencode serve --service` processes started for this cycle.

    HOME alone is not enough: the managed server can carry a scrubbed environment
    (bun rewrites HOME for its own children), the match then misses, and the caller
    blocks on the pipe that process holds — a 16-19 minute stall per capped cycle
    (run-43b9011b, run-63d5287a). The server is started with the CYCLE's workdir as
    its cwd, which is unique per team and per run, so cwd identifies it independently.
    """
    if not home and not wd:
        return
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes()
            if b"--service" not in cmd or b"opencode" not in cmd:
                continue
            envb = (p / "environ").read_bytes().decode("utf-8", "replace")
            cwd = os.readlink(p / "cwd")
        except OSError:
            continue
        ours = bool(home) and f"HOME={home}" in envb.split("\0")
        if not ours and wd:
            ours = str(cwd).startswith(str(wd))
        if ours:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(p.name), signal.SIGKILL)


def _opencode_log_tail(wd):
    logdir = Path(wd) / ".opencode-home" / "data" / "opencode" / "log"
    try:
        logs = sorted(logdir.glob("*"), key=lambda p: p.stat().st_mtime)
        if logs:
            return ("\n[opencode server log tail]\n"
                    + "\n".join(logs[-1].read_text(errors="replace").splitlines()[-15:]))
    except OSError:
        pass
    return ""


def blue_feed_loop(n, args, creds, t0, stop, llm_lock, first_delay=0.0):
    if first_delay:
        stop.wait(first_delay)
        if stop.is_set():
            return
    while not stop.is_set() and (time.time() - t0) < (args.duration_min - 2) * 60:
        started = time.time()
        elapsed = int((time.time() - t0) / 60)
        remain = args.duration_min - elapsed
        wd = Path(args.run_dir) / f"blue-team{n}"
        home = wd / ".opencode-home"
        for sub in ("data", "config", "cache"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        svc_cfg = home / "config" / "opencode"
        svc_cfg.mkdir(parents=True, exist_ok=True)
        # Fresh OS-assigned port every cycle: a fixed 49370+n collides with any orphaned
        # opencode service left by an earlier run/team on this host.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            svc_port = sock.getsockname()[1]
        (svc_cfg / "service.json").write_text(json.dumps({"port": svc_port}))
        # The child is an unattended model with an auto-approved shell. Handing it the driver's
        # environment hands it the Proxmox token and the dashboard bearer; only the OS/terminal
        # variables and the one provider key it needs cross the boundary.
        _KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "SHELL",
                 "TMPDIR", "USER", "LOGNAME")
        env = {name: os.environ[name] for name in _KEEP if name in os.environ}
        env.update({"HOME": str(home), "XDG_DATA_HOME": str(home / "data"),
                    "XDG_CONFIG_HOME": str(home / "config"),
                    "XDG_CACHE_HOME": str(home / "cache")})
        try:
            # the same key the workdir's config asks opencode for, exported where opencode
            # reads env ({env:...} in opencode.jsonc resolves against this process)
            _base_url, _ = endpoints.blue_ep(args, n)
            _key_env = endpoints.key_env_name(_base_url) or "OPENROUTER_API_KEY"
            env[_key_env] = endpoints.api_key(_base_url)
        except RuntimeError:
            pass
        try:
            notebook = (wd / "NOTEBOOK.md").read_text()[:2500] if (wd / "NOTEBOOK.md").exists() \
                else "(no notebook yet)"
            try:
                log_tail = "\n".join((wd / "LOG.md").read_text().splitlines()[-5:]) or "(empty)"
            except OSError:
                log_tail = "(no LOG.md yet)"
            prompt = blue_prompt.blue_cycle_prompt(n, creds, args, elapsed, remain,
                                                   blue_prompt.scoreboard_delta(args.run_dir, f"team{n}"),
                                                   inject_sync.inject_brief(creds, f"team{n}"),
                                                   notebook, log_tail)
            cycles = wd / "cycles"
            cycles.mkdir(exist_ok=True)
            r = run_cycle_with_retry(args, prompt, wd, env, llm_lock, stop, team=n,
                                     cap=inject_deadline_cap(args, creds, n))
            out = re.sub(r"\x1b\[[0-9;]*m", "", (r.stdout or "") + (r.stderr or ""))
            if r.returncode != 0:
                out += _opencode_log_tail(wd)
            (cycles / f"cycle-T+{elapsed:03d}.prompt.txt").write_text(prompt)
            (cycles / f"cycle-T+{elapsed:03d}.output.log").write_text(out)
            with (wd / "feed.log").open("a") as f:
                f.write(f"\n===== cycle T+{elapsed} rc={r.returncode} =====\n{out[-2000:]}\n")
            log(f"blue-team{n} cycle T+{elapsed} rc={r.returncode}")
        except subprocess.TimeoutExpired as exc:
            reason = getattr(exc, "reason", "")
            # An inject cut is a deadline, not a slow cycle: the gate reads "(window)"
            # and must not count it against the timeout budget.
            window = reason in ("window", "inject")
            write_cycle_timeout(wd, elapsed, window=window)
            where = {"window": " at the event window",
                     "inject": " at the inject close (cycle shortened to submit in time)",
                     }.get(reason, " at the cycle cap")
            log(f"blue-team{n} cycle T+{elapsed} TIMED OUT{where}")
        except Exception as e:
            log(f"blue-team{n} feed error: {e}")
        took = time.time() - started
        stop.wait(min(600, max(30, core.CYCLE_TARGET_PERIOD - took)))

    # Stay alive until the supervisor stops us: exiting at the (duration-2)
    # budget made the supervisor report a DIED worker and fail an otherwise
    # healthy run (live: cde run-65e60fc7, T+44min).
    stop.wait()

def finalize_blue_narratives(args):
    """Write a blue narrative for every team that ran, whatever its cycles did. Never raises.

    opencode only writes REPORT.md when a cycle ends with judgement to record, so a timed-out,
    crashed or never-started cycle left a blue side that really ran with a stub report. This
    narrative is the harness's own record and says so in its first line.
    """
    run_dir = Path(getattr(args, "run_dir", None) or ".")
    for n in range(1, (getattr(args, "teams", 0) or 0) + 1):
        wd = run_dir / f"blue-team{n}"
        if not wd.is_dir():
            continue
        report = wd / "REPORT.md"
        if report.exists() and report.stat().st_size > 1024:
            continue
        lines = [f"# Blue team {n} — after-action narrative (harness-synthesized)",
                 "",
                 "opencode did not write REPORT.md for this team, so the harness filed this "
                 "reconstruction",
                 "from its own records. It is NOT blue's own account.",
                 ""]
        feed = wd / "feed.log"
        if feed.exists():
            cycles = [ln.strip() for ln in feed.read_text().splitlines()
                      if ln.startswith("===== cycle")]
            events = [ln.strip() for ln in feed.read_text().splitlines()
                      if ln.startswith("===== ") and not ln.startswith("===== cycle")]
            lines += [f"## Cycles ({len(cycles)} recorded)", ""]
            lines += [f"- {c}" for c in cycles] or ["- none: no cycle completed"]
            if events:
                lines += ["", "## Other feed events", ""] + [f"- {e}" for e in events]
        else:
            lines += ["## Cycles", "", "- no feed.log: the blue loop never started"]
        log_md = wd / "LOG.md"
        if log_md.exists():
            body = [ln for ln in log_md.read_text().splitlines()
                    if not ln.startswith("# Blue team") and ln.strip()]
            if body:
                lines += ["", "## blue LOG.md (verbatim, last 40 lines)", ""] + body[-40:]
        try:
            delta = blue_prompt.scoreboard_delta(args.run_dir, f"team{n}")
        except Exception:
            delta = "(scoreboard delta unavailable)"
        if delta:
            lines += ["", "## Scored services at the end of the event", "", str(delta)]
        body = "\n".join(lines) + "\n"
        try:
            core.write_evidence(report, body)
            log(f"blue-team{n}: REPORT.md synthesized by the harness ({len(body)} bytes)")
        except OSError as e:
            log(f"WARNING: could not write blue-team{n} REPORT.md: {e}")


# the rehearsal gate finds this string and nothing else, so a timeout that skips it passes
# silently; a window cut carries its reason, so the gate can ignore it (it is not a slow cycle).
def write_cycle_timeout(wd, elapsed, *, window=False):
    with (Path(wd) / "feed.log").open("a") as f:
        f.write(f"\n===== cycle T+{elapsed} TIMEOUT{' (window)' if window else ''} =====\n")


# One lock acquisition per attempt: wrapping the attempt AND its retry held the lock for up to
# 2 x CYCLE_TIMEOUT and starved every other team of a whole cycle on the shared endpoint. The
# retry is skipped once stop is set, so teardown is never held up by a doomed second attempt.
def run_cycle_with_retry(args, prompt, wd, env, llm_lock, stop, team=None, ep=None,
                         cap=None):
    who = team if team is not None else "?"
    # ep/cap are only passed through when set: test doubles patch the base signature
    kw = {}
    if ep is not None:
        kw["ep"] = ep
    if cap is not None:
        kw["cap"] = cap
    with llm_lock:
        r = _opencode_run(args, prompt, wd, env, stop=stop, **kw)
    if r.returncode != 0 and not stop.is_set():
        log(f"blue-team{who} cycle rc={r.returncode} — retrying once (lock released)")
        with llm_lock:
            r = _opencode_run(args, prompt, wd, env, stop=stop, **kw)
    return r


def inject_deadline_cap(args, creds, n):
    """Shrink this cycle so it ends early enough to write and submit a closing inject.

    Two teams lost inject windows by starting a full-cap cycle minutes before the
    close (51 s late once, never got a cycle the other time). The agent still has to
    submit during the cycle; the cap only guarantees it is not still working when
    the window shuts.
    """
    cap = getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT
    close_in = inject_sync.next_close_in_min(creds, f"team{n}")
    if close_in is None:
        return None
    budget = int(close_in * 60) - 150
    return budget if 60 <= budget < cap else None
