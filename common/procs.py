import contextlib
import os
import signal
import subprocess
import threading




def _log(msg):
    import time
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


TREE_STOP_GRACE = 30


class ScrimTimeout(subprocess.TimeoutExpired):

    def __init__(self, cmd, timeout):
        super().__init__(cmd, timeout)
        self.cmd, self.timeout = cmd, timeout

    def __str__(self):
        return (f"command timed out after {self.timeout}s (its whole process group was "
                f"signalled SIGINT then SIGKILL, so no orphaned grandchild still holds a "
                f"lock or keeps mutating infrastructure): "
                f"{' '.join(str(c) for c in self.cmd[:6])}"
                + (" ..." if len(self.cmd) > 6 else "")
                + " — resume the run with --skip-deploy/--from-phase (or --resume-event "
                  "if T0 was already recorded)")


def _kill_tree(proc, grace=TREE_STOP_GRACE):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGINT)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


def _reap(proc):
    out, err = [], []
    for stream, sink in ((proc.stdout, out), (proc.stderr, err)):
        if stream is None:
            continue
        try:
            sink.append(stream.read() or "")
        except (OSError, ValueError):
            pass
    with contextlib.suppress(Exception):
        proc.wait(timeout=5)
    return "".join(out), "".join(err)


# Own session so a timeout reaps the whole tree: subprocess.run kills only the direct child, leaving grandchildren holding the deploy lock.
def run_tree(cmd, cwd=None, env=None, timeout=None, check=True, tail=None,
             stdin_text=None, grace=TREE_STOP_GRACE, **subprocess_kw):
    for meaningless in ("capture_output", "text", "universal_newlines"):
        subprocess_kw.pop(meaningless, None)
    if subprocess_kw.pop("input", None) is not None:
        raise TypeError("run_tree takes stdin_text=, not input=")
    if subprocess_kw:
        raise TypeError("run_tree got unexpected keyword argument(s): "
                        + ", ".join(sorted(subprocess_kw)))
    cmd = [str(c) for c in cmd]
    _log("$ " + " ".join(cmd[:6]) + (" ..." if len(cmd) > 6 else ""))
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, text=True,
                            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc, grace)
        out, err = _reap(proc)
        raise ScrimTimeout(cmd, timeout) from None
    except BaseException:
        _kill_tree(proc, grace)
        out, err = _reap(proc)
        raise
    r = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if tail and r.stdout:
        print("\n".join(r.stdout.splitlines()[-tail:]))
    if check and r.returncode != 0:
        raise RuntimeError(f"command failed rc={r.returncode}: {(r.stderr or '')[-800:]}")
    return r


def run(cmd, cwd=None, env=None, timeout=None, check=True, tail=None):
    return run_tree(cmd, cwd=cwd, env=env, timeout=timeout, check=check, tail=tail)


# Password on stdin, not argv (world-readable via ps); sudo -S takes the script after the password on the same stream.
def box_sudo_stdin(base, host, box_pw, script):
    return list(base) + [host, "sudo -S -p '' bash -s"], box_pw + "\n" + script
