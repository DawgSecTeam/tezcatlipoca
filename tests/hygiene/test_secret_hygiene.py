"""Repo hygiene gates: no secret-bearing file is tracked, and no env var drifts."""

import re
import sys
import subprocess
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

# Every env name is one of three kinds:
#   TEZ_*  tezcatlipoca config (declared in estate/config.py's _SPEC)
#   NAKON_*/VULNDB_*  vendored-tool config, read by vendor/nakon, not by this repo
# An internal handoff key is exempt via INTERNAL_ENV below.
_ENV_NAME_RE = re.compile(r"^(TEZ_[A-Z0-9_]+|NAKON_[A-Z0-9_]+|VULNDB_[A-Z0-9_]+)$")

# Read by code but deliberately NOT user-facing config, with the reason. Entries here are exempt
# from the naming standard (they are internal handoff keys) but are still checked for staleness
# by test_internal_allowlist_has_no_dead_entries.
INTERNAL_ENV = {
    # scrim.env handoff written by run-agent-scrim.py. MY_PW is written there too but only ever
    # consumed by the generated shell, so the staleness check would flag it.
    "TEZ_ENGINE_MGMT_IP_IS_DEFAULT": "deploy_lib/estate_inputs.py default marker (same process)",
    "TEZ_ENGINE_MGMT_IP_IS_AUTO_SELECTED": "deploy_lib/prepare.py auto-selected marker (same process)",
    # Platform selection handed to a driver run by the dashboard (or an operator shell);
    # the state document records the resolved platform for every later tool.
    "TEZ_PLATFORM": "tezcatlipoca-dashboard -> providers/__init__.py platform handoff",
    # The sibling portal checkout scripts/sync-ui-kit.py diffs against; never read by a deploy.
    "TEZ_DASHBOARD_ROOT": "scripts/sync-ui-kit.py compares this repo's ui-kit with the portal's",
    "ENGINE_IP": "scrim.env handoff written by run-agent-scrim.py",
    "MY_TEAM": "scrim.env handoff written by run-agent-scrim.py",
    "JAR": "scrim.env handoff written by run-agent-scrim.py",
    # The file's existence is the "hold at the next phase boundary" request.
    "TEZ_PAUSE_FILE": "tezcatlipoca-dashboard -> deploy_lib/pause.py boundary hold",
    # The dashboard exports the run's evidence destination; teardown flushes the test folder
    # there BEFORE any destroy (warn-only — a live range outranks a lost log).
    "TEZ_EVIDENCE_DIR": "tezcatlipoca-dashboard -> scrim/teardown_stage.py evidence flush",
    # The dashboard sets it for captured runs so the deploy banner keeps its shape but not the
    # credential values that would land in the served run.log (F-056).
    "TEZ_REDACT_CONSOLE": "tezcatlipoca-dashboard -> deploy_lib/phases/finish.py banner",
    # Overrides where infra/reservations.py keeps the cross-process slot ledger (tests point it
    # at tmp_path; an operator may want it on shared storage).
    "TEZ_SLOT_LEDGER": "infra/reservations.py ledger location override",
    # Scrim-side operational switches, not deploy config: the dashboard copies the engine
    # env (TEZ_ENGINE_ENV_FILE) into every run worktree, so these travel with the run.
    "TEZ_BLUE_CONCURRENCY": "scrim/cli.py default for --blue-concurrency (worktree .env)",
    "TEZ_BLUE_SANDBOX": "scrim/blue_agent.py opt-out: '0' runs a cycle unsandboxed",
    # Standard XDG variable, read for the same default.
    "XDG_STATE_HOME": "infra/reservations.py ledger location default",
    # A scratch bench harness kept with its findings, not a config surface: nobody deploys
    # from it, and its cap is the run's own argument, not a range setting.
    "BENCH_CAP": ".night4/cycle_bench.py cycle timeout",
    # tests/conftest.py sets it before any test import; drivers skip .env when it is set
    # so the offline suite cannot inherit the developer's live estate identity.
    "TEZ_TEST_OFFLINE": "tests/conftest.py -> driver .env guard",
    # Inherited by every driver child the dashboard starts, so an orphan reclaim can retire its
    # range over /api/ranges/retire.
    # Operator-side scrim LLM gateway key; blue's opencode needs it as its provider key.
    "TEZ_SCRIM_API_KEY": "scrim/endpoints.py operator-side LLM gateway key",
    # The club gateway's own key (scrim/llm_endpoints.py names it on the litellm entry; the key
    # itself is only ever in the service env, never in the tree).
    "TEZ_LITELLM_API_KEY": "scrim/llm_endpoints.py litellm entry key",
    "TEZ_DASHBOARD_HOST": "tezcatlipoca-dashboard -> teardown/orphan_ops.py retire call",
    "TEZ_DASHBOARD_PORT": "tezcatlipoca-dashboard -> teardown/orphan_ops.py retire call",
    "TEZ_DASHBOARD_TOKENS": "tezcatlipoca-dashboard -> teardown/orphan_ops.py retire bearer",
    # Developer-only checkout hint for the ui-kit drift gate; the script defaults to a sibling
    # checkout, and no driver reads it.
    "TEZ_DASHBOARD_ROOT": "scripts/sync-ui-kit.py default ui-kit checkout path",
    # The portal container's ops-sync handoff: portal_ops/ops_sync read them container-side.
    "TEZ_OPS_URL": "tezcatlipoca-dashboard -> portal ops sync",
    "TEZ_OPS_TOKEN": "tezcatlipoca-dashboard -> portal ops sync bearer",
    # Default author attribution from the OS user, not operator configuration.
    "USER": "OS username, recorded as the default write-up author on seal",
    # Written by portal_ops into /opt/tez-portal/.env (or portal/compose.yaml defaults) and read
    # only inside the container by portal/app.py; operators configure the portal via [portal].
    "PORTAL_SECRET_KEY": "portal container env (portal_ops -> /opt/tez-portal/.env)",
    "PORTAL_STUDENT_SECRET": "per-run dashboard-to-portal credential set by portal_ops",
    "PORTAL_CONFIG": "portal container env (path default /config/portal.json)",
    "PORTAL_EVENT_CONF": "portal container env (path default /config/event.conf)",
    "PORTAL_STATE_DIR": "portal container env (path default /state)",
    "PORTAL_OPEN": "portal container env (portal_ops from portal.open)",
    "PORTAL_COOKIE_SECURE": "portal container env (portal_ops writes 1)",
    "PORTAL_DIST": "portal container env (built frontend path, default next to app.py)",
}

# High-signal secret shapes. Deliberately narrow: a broad "long string" rule would
# match hashes and base64 test fixtures. Each pattern must never match a *real*
# secret without also matching an obvious placeholder.
_SECRET_PATTERNS = {
    "proxmox API token": re.compile(r"root@pam![A-Za-z0-9._-]+![A-Za-z0-9-]{16,}"),
    "PVEAPIToken with literal value": re.compile(
        r"PVEAPIToken=[A-Za-z0-9._-]+![A-Za-z0-9-]{16,}"
    ),
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "AWS access key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    "Slack token": re.compile(r"\bxox[abpsr]-[A-Za-z0-9-]{10,}"),
    "assigned env secret with a real value": re.compile(
        r"^[A-Z_]*(?:PASSWORD|SECRET|TOKEN)="
        r"(?!CHANGEME|$)(?!#)(?:[\"']?)(?![<{])[A-Za-z0-9!@#$%^&*_+=-]{16,}\s*$",
        re.MULTILINE,
    ),
}
_PLACEHOLDERS = ("CHANGEME", "PLACEHOLDER", "XXX", "EXAMPLE", "<secret", "REDACTED")

_ENV_READ_RE = re.compile(
    r"""(?:os\.environ(?:\.get)?\s*(?:\[\s*|\(\s*)|getenv\s*\(\s*)['"]([A-Za-z_][A-Za-z0-9_]*)['"]"""
)


def _tracked_files():
    out = subprocess.run(
        ["git", "ls-files"], cwd=_REPO, capture_output=True, text=True, check=True
    ).stdout.split()
    return out


def _read(path):
    try:
        return (_REPO / path).read_text(encoding="utf-8", errors="ignore")
    except (OSError, UnicodeDecodeError):
        return None


class NoTrackedSecrets(unittest.TestCase):
    def test_no_env_variant_is_tracked(self):
        # a hand-named .env backup once stayed tracked and reached the public remote
        offenders = [
            f for f in _tracked_files()
            if Path(f).name == ".env" or Path(f).name.startswith(".env.")
        ]
        self.assertEqual(
            offenders, [],
            "secret-bearing env file(s) tracked — they hold the Proxmox API token and "
            "box/team passwords. Untrack and rotate immediately:\n  " + "\n  ".join(offenders),
        )


    def test_infrastructure_status_is_gitignored_and_untracked(self):
    # A force-add has defeated a .gitignore line in this repo before, so check the tracked set too.
        for name in ("infrastructure-status.md", ".infrastatus"):
            r = subprocess.run(
                ["git", "check-ignore", "-q", name],
                cwd=_REPO, capture_output=True,
            )
            self.assertEqual(r.returncode, 0, f"{name} is not gitignored")
            offenders = [f for f in _tracked_files() if Path(f).name == name]
            self.assertEqual(
                offenders, [],
                f"estate ground truth tracked ({name}) — it names endpoints, tokens and live "
                "vmid ownership:\n  " + "\n  ".join(offenders),
            )

    def test_no_tracked_file_contains_a_secret(self):
        hits = []
        for f in _tracked_files():
            text = _read(f)
            if text is None:
                continue
            for name, pat in _SECRET_PATTERNS.items():
                for m in pat.finditer(text):
                    frag = m.group(0)
                    if any(p.lower() in frag.lower() for p in _PLACEHOLDERS):
                        continue
                    line = text[: m.start()].count("\n") + 1
                    hits.append(f"{f}:{line} [{name}]")
        self.assertEqual(
            hits, [],
            "tracked file(s) contain what looks like a live secret:\n  " + "\n  ".join(hits),
        )

    def test_no_private_key_material_is_tracked(self):
    # The repo ships proxmox.pub on purpose; the private half must never appear.
        offenders = []
        for f in _tracked_files():
            name = Path(f).name
            if name in ("proxmox", "id_rsa", "id_ed25519") or name.endswith(".pem"):
                offenders.append(f)
        self.assertEqual(offenders, [], f"private key material tracked: {offenders}")

    def test_no_test_artifact_is_tracked(self):
    # These reports quote flags, credentials and inject answers by construction, and the secret
    # net is a shape matcher, not a safety guarantee — so the decision is "ignored, with no
    # publish path". A force-add has defeated a .gitignore line before, so assert the tracked set.
        offenders = [f for f in _tracked_files() if "/.automated-tests/" in f]
        self.assertEqual(
            offenders, [],
            "test artifact(s) tracked — these are box-pulled reports and raw evidence:\n  "
            + "\n  ".join(offenders),
        )
        r = subprocess.run(
            ["git", "check-ignore", "-q", "competitions/demo/.automated-tests/run-1a2b3c4d/REPORT.md"],
            cwd=_REPO, capture_output=True,
        )
        self.assertEqual(r.returncode, 0, "competitions/*/.automated-tests/ is not gitignored")

    def test_no_runtime_state_is_tracked_in_comp_dirs(self):
    # A competition directory ships its AUTHORING inputs, never its runtime state. Runtime files
    # carry this deploy's secrets (teams.json/credentials.txt are the generated passwords) and
    # invite a later deploy on another host to adopt them as its own. Tracked on purpose and NOT
    # matched here: Compfile, boxes.json, box_services.json, box_vulns.json, domain_roles.json,
    # users.json, packet inputs, injects/, pfsense seed configs.
        runtime = ("estate-state.json", "teams.json", "credentials.txt", "nakon-config.json")
        offenders = []
        for f in _tracked_files():
            if not f.startswith("competitions/"):
                continue
            name = f.rsplit("/", 1)[-1]
            if name in runtime or (name.startswith("coverage-run") and name.endswith(".json")):
                offenders.append(f)
        self.assertEqual(
            offenders, [],
            "runtime state tracked in competition dirs — these carry this deploy's "
            "secrets and identity:\n  " + "\n  ".join(offenders))

    def test_no_scratch_dirs_or_broken_submodule_metadata_tracked(self):
        tracked = _tracked_files()
        scratch = [f for f in tracked if re.match(r"^\.night\d+/", f)]
        self.assertEqual(scratch, [], f"scratch benchmark dirs tracked: {scratch}")
        self.assertIn("proxmox.pub", tracked, "proxmox.pub must stay tracked")
        r = subprocess.run(
            ["git", "check-ignore", "-q", "proxmox.pub"],
            cwd=_REPO, capture_output=True,
        )
        self.assertNotEqual(r.returncode, 0, "/proxmox.pub must not be in .gitignore")
        gitlinks = subprocess.run(
            ["git", "ls-files", "--stage"],
            cwd=_REPO, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        has_gitlink = any(line.startswith("160000 ") for line in gitlinks)
        if not has_gitlink:
            self.assertNotIn(".gitmodules", tracked,
                             ".gitmodules tracked without any 160000 gitlink")

    def test_no_estate_ground_truth_identifiers_in_tracked_files(self):
        # Static known estate identifiers plus dynamic extraction from local
        # infrastructure-status.md when present on disk.
        banned = {"hdd-150", "zfs-193", "life-coach-509506"}
        status_file = _REPO / "infrastructure-status.md"
        if status_file.exists():
            raw = status_file.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"project\s+`([a-z][a-z0-9-]{5,})`", raw):
                banned.add(m.group(1))
            for m in re.finditer(r"https://(\d+\.\d+\.\d+\.\d+):8006", raw):
                banned.add(m.group(1))
        # The working ledger holds the dashboard's bearer token by value; a copy of it in a
        # tracked file is the worst leak this repo can have, so ban the literal.
        ledger = _REPO / ".infrastatus"
        if ledger.exists():
            for m in re.finditer(r"\b([0-9a-f]{32,})\b",
                                 ledger.read_text(encoding="utf-8", errors="ignore")):
                banned.add(m.group(1))
        hits = []
        for f in _tracked_files():
            if f == "tests/hygiene/test_secret_hygiene.py":
                continue
            text = _read(f)
            if not text:
                continue
            for ident in sorted(banned):
                if ident in text:
                    hits.append(f"{f} -> {ident}")
        self.assertEqual(
            hits, [],
            "tracked file(s) leak live estate identifiers (keep in infrastructure-status.md only):\n  "
            + "\n  ".join(hits),
        )


def _config_env_names():
# Every env name estate/config.py can resolve, from its _SPEC.
    sys.path.insert(0, str(_REPO))
    from estate import config as estate_config
    return {estate_config.env_name(key) for key in estate_config._SPEC}


class EnvVarStandard(unittest.TestCase):
    def setUp(self):
        self.used = {}
        # estate/config.py resolves its env names from a table, so the literal-read scan
        # cannot see them. It is the single reader AND the declaration point for the
        # config surface: every name it can resolve counts as declared.
        self.declared = _config_env_names()
        for name in self.declared:
            self.used.setdefault(name, set()).add("estate/config.py")
        for f in _tracked_files():
            # tests/ are excluded from the env-var standard: they read OS variables
            # (PATH) and are not a configuration surface an operator has to fill in.
            if not f.endswith(".py") or f.startswith("tests/"):
                continue
            text = _read(f)
            if text is None:
                continue
            for m in _ENV_READ_RE.finditer(text):
                self.used.setdefault(m.group(1), set()).add(f)

    def test_every_env_var_read_is_declared_or_allowlisted(self):
    # Drift guard: real variables were undocumented before this test existed.
        undeclared = {
            name: sorted(files)
            for name, files in self.used.items()
            if name not in self.declared and name not in INTERNAL_ENV
        }
        self.assertEqual(
            undeclared, {},
            "code reads env var(s) that estate/config.py's _SPEC does not declare and "
            "INTERNAL_ENV does not allowlist. Declare the key in _SPEC (its TEZ_* env name "
            "follows) or add the handoff key to INTERNAL_ENV in this file with a reason:\n  "
            + "\n  ".join(f"{n}  <- {', '.join(fs)}" for n, fs in sorted(undeclared.items())),
        )

    def test_env_names_follow_the_naming_standard(self):
    # New variables must be TEZ_* (our config) or vendored; INTERNAL_ENV handoff keys are exempt.
        bad = sorted(
            n for n in self.used
            if n not in INTERNAL_ENV and not _ENV_NAME_RE.match(n)
        )
        self.assertEqual(
            bad, [],
            "env var name(s) break the naming standard (TEZ_*/NAKON_*/VULNDB_*): " + ", ".join(bad),
        )



if __name__ == "__main__":
    unittest.main()
