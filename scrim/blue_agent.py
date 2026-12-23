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
# Poll in short slices so the event deadline can abort a cycle mid-wait.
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


# Advertising more context than the endpoint really has makes opencode self-compact fatally.
def assert_local_ctx(base_url):
    n_ctx = local_endpoint_n_ctx(base_url)
    if n_ctx is None:
        log(f"WARNING: could not read n_ctx from {base_url}/props — "
            f"assuming it holds the advertised {LOCAL_BLUE_CTX}")
    elif n_ctx < LOCAL_BLUE_CTX:
        raise SystemExit(f"local blue endpoint {base_url} has n_ctx={n_ctx}, below the "
                         f"advertised {LOCAL_BLUE_CTX} — restart llama.cpp with a larger -c")


def credlist_literal(box_creds):
    """Bash array for scrim.env; semicolon-separated entries inside ( ) are a syntax error."""
    return "(" + " ".join(shlex.quote(f"{u}:{pw}") for u, pw in box_creds.items()) + ")"


def assert_model_served(base_url, model):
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
        raise SystemExit(
            f"  ERROR: cannot read {base_url}/models ({exc}) — refusing to stage a model "
            f"this preflight cannot verify. Fix the endpoint/key, then re-run.")
    if not ids:
        raise SystemExit(
            f"  ERROR: {base_url}/models advertised no models — refusing to stage "
            f"{model!r} against a backend that proves nothing. Fix the endpoint or pass "
            f"its own model id.")
    if model not in ids:
        raise SystemExit(
            f"blue model {model!r} is not served by {base_url} (served: {', '.join(sorted(ids))}) "
            "— pass the endpoint's own model id (a gateway groups models under its own names)")


def preflight_blue_models(args):
    seen = set()
    for n in range(1, args.teams + 1):
        base_url, blue_model = endpoints.blue_ep(args, n)
        pair = (base_url, blue_model)
        if pair not in seen:
            assert_model_served(base_url, blue_model)
            seen.add(pair)
    red_pair = (getattr(args, "llm_base_url", None), getattr(args, "red_model", None))
    if all(red_pair) and red_pair not in seen:
        assert_model_served(*red_pair)


QUETZALCOATL_REPO = ""


def _stage_quetzalcoatl(wd):
    from estate import config as estate_config
    dest = Path(wd) / "quetzalcoatl"
    if dest.exists():
        return True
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
        # Jar stays inside the workdir: bwrap masks the run dir, breaking qlogin/myscore/score.py.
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
            .replace("{API_KEY_FIELD}", ("{env:%s}" % key_env) if key_env else "local")
            .replace("{MODEL_ID}", blue_model)
            .replace("{CTX}", str(LOCAL_BLUE_CTX) if local_blue else "120000")
            .replace("{OUT}", "4000" if local_blue else "16000")
            .replace("{EFFORT}", "" if local_blue else endpoints.effort_json(args.reasoning_effort)))
        log(f"blue workdir team{n} ready ({blue_model} @ {base_url})")
    # Record blue identity now: teardown must not guess workdir names (INV5).
    test_folder.record_blue_agents(args, run_dir)


class CycleTimeout(subprocess.TimeoutExpired):
    def __init__(self, cmd, timeout, reason):
        super().__init__(cmd, timeout)
        self.reason = reason


SANDBOX_ENV = "TEZ_BLUE_SANDBOX"


def _data_root(*paths):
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
    """An /etc/ssh overlay owned by the invoking uid so ssh sees root ownership inside bwrap --uid 0."""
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
    if os.environ.get(SANDBOX_ENV) == "0":
        return []
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError(
            f"{SANDBOX_ENV} is not '0' but bwrap is not on PATH — refusing to run a blue "
            "cycle unsandboxed (install bubblewrap, or set " f"{SANDBOX_ENV}=0 deliberately)")
    home = Path.home().resolve()
    # bwrap resolves bind sources against its own cwd, so wd must be absolute.
    wd = Path(wd).resolve()
    wd_resolved = wd
    # Mask the operator $HOME and any estate root outside it (sandbox containment).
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
    # --uid 0: our uid maps to root inside, so ssh's ownership check passes.
    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--uid", "0", "--gid", "0",
            "--ro-bind", str(_sandbox_etc_ssh(wd)), "/etc/ssh"]
    for mask in dict.fromkeys(masks):
        if Path(mask) == wd_resolved:
            continue
        argv += ["--tmpfs", str(mask)]
    opencode_bin = shutil.which("opencode")
    if opencode_bin:
        bin_dir = Path(opencode_bin).resolve().parent
        if bin_dir == home or home in bin_dir.parents:
            argv += ["--ro-bind", str(bin_dir), str(bin_dir)]
    return argv + ["--bind", str(wd), str(wd), "--die-with-parent", "--"]


def _opencode_run(args, prompt, wd, env, stop=None, ep=None, cap=None):
    m = re.search(r"team(\d+)$", wd.name)
    n_team = int(m.group(1)) if m else 1
    base_url, blue_model = ep or endpoints.blue_ep(args, n_team)
    # opencode resolves its project from $PWD, which subprocess cwd= does not update.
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
            if time.time() >= deadline or (stop is not None and stop.is_set()):
                if stop is not None and stop.is_set():
                    reason = "window"
                elif cap != (getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT):
                    reason = "inject"
                else:
                    reason = "cap"
                break
    # killpg: opencode leaves a server grandchild holding the pipes open.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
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
        # OS-assigned port each cycle: a fixed port collides with orphaned opencode services.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            svc_port = sock.getsockname()[1]
        (svc_cfg / "service.json").write_text(json.dumps({"port": svc_port}))
        # Safety: never hand the child the driver's env (Proxmox token, dashboard bearer).
        _KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "SHELL",
                 "TMPDIR", "USER", "LOGNAME")
        env = {name: os.environ[name] for name in _KEEP if name in os.environ}
        env.update({"HOME": str(home), "XDG_DATA_HOME": str(home / "data"),
                    "XDG_CONFIG_HOME": str(home / "config"),
                    "XDG_CACHE_HOME": str(home / "cache")})
        try:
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

    stop.wait()

def finalize_blue_narratives(args):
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


# The rehearsal gate greps this exact string; a window cut carries its reason.
def write_cycle_timeout(wd, elapsed, *, window=False):
    with (Path(wd) / "feed.log").open("a") as f:
        f.write(f"\n===== cycle T+{elapsed} TIMEOUT{' (window)' if window else ''} =====\n")


# One lock acquisition per attempt; holding it across the retry starved every other team.
def run_cycle_with_retry(args, prompt, wd, env, llm_lock, stop, team=None, ep=None,
                         cap=None):
    who = team if team is not None else "?"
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
    cap = getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT
    close_in = inject_sync.next_close_in_min(creds, f"team{n}")
    if close_in is None:
        return None
    budget = int(close_in * 60) - 150
    return budget if 60 <= budget < cap else None
