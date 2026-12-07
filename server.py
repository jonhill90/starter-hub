#!/usr/bin/env python3
"""Starter-Hub: a local web page that inspects, checks, dry-runs and runs hosts/rebuild-k8s.sh.

Spec: central-hub's docs/specs/0014-starter-hub-day0-bootstrap-container.md; its own repository since central-hub's
D-0067. Python 3 standard library only.

It adds no rebuild logic of its own: the stages are read from hosts/rebuild-k8s.sh itself, and an
apply runs that script with a fixed argument list (no shell, no free-form command). A dry-run
changes nothing: it checks the script's syntax, on dev asks the script's own read-only --fit, and
prints the exact command an apply would run. Two more read-only views: the connection check (one GET to the
Proxmox API's version with the token the rebuild uses, and the secrets store's health when one is set) and the
dry-run preview (the plan for the chosen stages, and the last fit answer), which start no process of the script.

Usage: server.py [--host 127.0.0.1] [--port 8088] [--token <value>|auto | --no-token]
                 [--config DIR] [--repo DIR] [--work DIR] [--allow-prod-apply] [--allow-host NAME]
--repo is a central-hub checkout holding hosts/rebuild-k8s.sh (default /opt/central-hub, where the image puts it).
A bind to anything but a loopback address needs an explicit --token (the container passes
--token auto); --no-token is allowed on a loopback bind only. The launch token is printed once,
in the start line, and is good for one sign-in, which sets a session cookie.
"""
import argparse
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
RUNNER_REL = "hosts/rebuild-k8s.sh"
TARGETS = ("dev", "prod")
MODES = ("dry-run", "apply")
# Never offered: a teardown deletes VMs (a delete in prod needs the owner's typed go, AGENTS.md rule 1).
EXCLUDED_STAGES = ("teardown",)
STAGE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
REQUIRED_ENV_KEYS = ("ENV_NAME", "VM_ID_MIN", "VM_ID_MAX", "TFVARS", "TFSTATE", "TOFU_ENV", "INVENTORY")
MAX_BODY = 16 * 1024
MAX_LINES = 20000
MAX_LINE_CHARS = 2000
KEEP_RUNS = 20
CANCEL_GRACE_S = 30

# What each stage of hosts/rebuild-k8s.sh does, for the page only. The list of stages and their order
# always come from the script; a stage missing here is still offered, with a plain description.
STAGE_INFO = {
    "preflight": ("Preflight", "dev only: the Proxmox node's free memory before the VMs are made"),
    "vms": ("Cluster / nodes", "tofu apply in hosts/terraform/home/k8s: the node VMs"),
    "cluster": ("Cluster / nodes", "playbooks/k8s.yml: Kubernetes on the nodes"),
    "storage": ("Storage", "playbooks/k8s-storage.yml --tags disk: the data disks"),
    "openbao-seal": ("Secrets / OpenBao", "the in-cluster store's seal key on its node, before Argo CD makes the store"),
    "restore": ("Storage", "RESTORE_HOOK: the app volumes from the newest backup"),
    "gitops": ("GitOps / Argo CD", "playbooks/k8s-gitops.yml: Argo CD and its root Application"),
    "secrets": ("Secrets / OpenBao", "seeds namespace secret-source from SECRET_SOURCE_FILE (skipped when unset)"),
    "openbao": ("Secrets / OpenBao", "registers the cluster's service-account key with the store (skipped when OPENBAO_ADDR is unset)"),
    "apps": ("GitOps / Argo CD", "waits until every Argo CD app is Synced and Healthy"),
    "gateway": ("Gateway / certs", "playbooks/k8s-gateway.yml: the Gateway and its smoke test"),
    "certs": ("Gateway / certs", "playbooks/k8s-certs.yml: certificates"),
    "identity": ("Identity / Keycloak", "playbooks/k8s-identity.yml: sign-in"),
    "ui": ("Identity / Keycloak", "the Argo CD UI and its single sign-on"),
    "checks": ("Verify", "the end-of-run checks, and the restore proof"),
    "identity-db": ("Identity / Keycloak", "Keycloak's database from the snapshot the restore used"),
    "dev-ca": ("Gateway / certs", "dev only: dev's certificate authority and the Gateway's HTTPS"),
    "openbao-measure": ("Secrets / OpenBao", "dev only: measures the box's path through the Gateway"),
    "openbao-handover": ("Secrets / OpenBao", "dev only: hands the store's admin login over once"),
    "identity-keycloak": ("Identity / Keycloak", "dev only: Keycloak, its realm and the sign-in proof"),
    "app-secrets": ("Secrets / OpenBao", "dev only: the apps' secrets into SOPS and OpenBao"),
    "backup": ("Verify", "playbooks/k8s-backup.yml: the backup timers"),
    "backup-drill": ("Verify", "the first backup and restore tests"),
    "ssh-ca-proof": ("Identity / Keycloak", "dev only: the SSH sign-in proof"),
    "panels": ("Verify", "dev only: read-only reads of the dashboards"),
}
HANDOFF = [
    {"name": "Argo CD", "detail": "after gitops, Argo CD follows the repository and syncs every app; Starter-Hub stops there"},
    {"name": "OpenBao", "detail": "the secrets store inside the cluster, unsealed by its seal key; External Secrets reads it"},
]
TOOLS = [  # name, required, version command
    ("bash", True, ["bash", "--version"]),
    ("curl", True, ["curl", "--version"]),  # rebuild-k8s.sh's Proxmox calls, and the connection check
    ("ansible-playbook", True, ["ansible-playbook", "--version"]),
    ("tofu", True, ["tofu", "version"]),
    ("ssh", True, ["ssh", "-V"]),
    ("git", False, ["git", "--version"]),
    ("helm", False, ["helm", "version", "--short"]),
    ("kubectl", False, ["kubectl", "version", "--client"]),
]

# Secret-looking text in a run's output. The run's own lines are redacted before they are kept, so
# no page, poll or event stream ever holds them.
PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
REDACTIONS = [
    (re.compile(PEM_BEGIN.pattern + r".*?(?:" + PEM_END.pattern + r"|$)"), "<redacted private key>"),
    (PEM_END, "<redacted private key>"),
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token)?\s*\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "<redacted jwt>"),
    (re.compile(r"\b[A-Za-z0-9._-]+@(?:pve|pam)![A-Za-z0-9._-]+[=:]\s*[0-9a-fA-F-]{36}\b"), "<redacted proxmox token>"),
    (re.compile(r"\b(?:hvs|hvb|hvr)\.[A-Za-z0-9_-]{20,}"), "<redacted token>"),
    (re.compile(r"\bAGE-SECRET-KEY-1[0-9A-Z]{20,}"), "<redacted age key>"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"), "<redacted github token>"),
    (re.compile(r"(?i)((?<![A-Za-z])[A-Za-z0-9_-]*(?:token|secret|password|passwd|passphrase|api[_-]?key|private[_-]?key|credential)"
                r"[A-Za-z0-9_]*[\"']?\s*[=:]\s*[\"']?)(?!<redacted|unbound variable|parameter null|is not set|not set\b)([^\s\"',;]+)"),
     r"\1<redacted>"),
    (re.compile(r"\b[0-9]{1,3}(?:\.[0-9]{1,3}){3}\b"), "<ip>"),
    (re.compile(r"\b[A-Za-z0-9._-]+\.ts\.net\b"), "<tailnet-name>"),
]
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CONNECT_TIMEOUT_S = 10
# OpenBao's /v1/sys/health answers by status code (its API docs): what each means for a rebuild.
OPENBAO_HEALTH = {200: ("ok", "initialized, unsealed and active"), 429: ("ok", "unsealed, a standby"),
                  472: ("warn", "a disaster-recovery secondary"), 473: ("warn", "a performance standby"),
                  501: ("warn", "not initialized"), 503: ("warn", "sealed")}


def redact(line: str, extra: tuple = ()) -> str:
    line = ANSI.sub("", line).replace("\r", "")
    for value in extra:
        if value:
            line = line.replace(value, "<redacted>")
    for pattern, repl in REDACTIONS:
        line = pattern.sub(repl, line)
    return line[:MAX_LINE_CHARS]


class LineRedactor:
    """redact() for one output stream, line after line. A private key's body spans lines: from a BEGIN
    line to its END line, nothing is kept but one '<redacted private key>'. A key that never ends hides
    the rest of the stream; finish() says so."""

    def __init__(self, extra: tuple = ()):
        self.extra = extra
        self.in_pem_block = False
        self.held = 0

    def __call__(self, line: str):
        """The line to keep, or None when the whole line is inside a key."""
        line = ANSI.sub("", line).replace("\r", "")
        if self.in_pem_block:
            end = PEM_END.search(line)
            if not end:
                self.held += 1
                return None
            self.in_pem_block, self.held = False, 0
            rest = line[end.end():]
            return self(rest) if rest.strip() else None
        begin = PEM_BEGIN.search(line)
        if begin and not PEM_END.search(line, begin.end()):
            self.in_pem_block = True
            return (redact(line[:begin.start()], self.extra) + "<redacted private key>")[:MAX_LINE_CHARS]
        return redact(line, self.extra)

    def finish(self):
        if self.in_pem_block:
            return f"starter-hub: {self.held} lines held back after a private key that never ended"
        return None


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def parse_stages(runner: Path) -> dict:
    """The stages hosts/rebuild-k8s.sh knows: its default_stages list, in order, then every other label
    of its run_stage case, in the script's order. A stage whose branch starts with the dev-only refusal
    is marked dev_only. Nothing is executed: the script is read as text."""
    text = runner.read_text(encoding="utf-8")
    m = re.search(r'^default_stages="([a-z0-9 -]+)"', text, re.M)
    defaults = m.group(1).split() if m else []
    body = re.search(r"^run_stage\(\) \{\n(.*?)^\}$", text, re.M | re.S)
    labels, dev_only = [], set()
    if body:
        lines = body.group(1).splitlines()
        for i, line in enumerate(lines):
            lm = re.match(r"^    ([a-z][a-z0-9-]*)\)(.*)$", line)
            if not lm:
                continue
            labels.append(lm.group(1))
            first = (lm.group(2).strip() or (lines[i + 1] if i + 1 < len(lines) else "")).strip()
            if first.startswith('[ "$ENV_NAME" = dev ] ||'):
                dev_only.add(lm.group(1))
    order = [s for s in defaults if s in labels] + [s for s in labels if s not in defaults]
    stages = []
    for i, name in enumerate(s for s in order if s not in EXCLUDED_STAGES):
        group, desc = STAGE_INFO.get(name, ("Other", "a stage of rebuild-k8s.sh (no description in Starter-Hub yet)"))
        stages.append({"name": name, "order": i + 1, "group": group, "description": desc,
                       "default": name in defaults, "dev_only": name in dev_only})
    return {"stages": stages, "defaults": [s for s in defaults if s not in EXCLUDED_STAGES],
            "excluded": list(EXCLUDED_STAGES)}


def read_env_file(path: Path) -> dict:
    """KEY=value lines of rebuild.env, read as text and never sourced. A value with $ or ` in it is
    reported as dynamic, not resolved."""
    values = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if not m:
            continue
        v = m.group(2).strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        values[m.group(1)] = None if ("$" in v or "`" in v) else v
    return values


class Run:
    def __init__(self, target, mode, stages, full, steps, display):
        self.id = uuid.uuid4().hex[:12]
        self.target, self.mode, self.stages, self.full = target, mode, stages, full
        self.steps, self.display = steps, display
        self.status = "running"
        self.exit_code = None
        self.started = time.time()
        self.ended = None
        self.lines = []
        self.proc = None
        self.cancel_requested = False
        self.cond = threading.Condition()

    def add(self, text, kind="out", extra=(), redactor=None):
        text = redactor(text) if redactor else redact(text, extra)
        if text is None:
            return
        with self.cond:
            if len(self.lines) < MAX_LINES:
                self.lines.append({"n": len(self.lines), "t": round(time.time() - self.started, 1),
                                   "kind": kind, "text": text})
            elif len(self.lines) == MAX_LINES:
                self.lines.append({"n": MAX_LINES, "t": round(time.time() - self.started, 1), "kind": "sys",
                                   "text": f"starter-hub: output cut at {MAX_LINES} lines; the run's own log has the rest"})
            self.cond.notify_all()

    def finish(self, status, code):
        with self.cond:
            self.status, self.exit_code, self.ended = status, code, time.time()
            self.cond.notify_all()

    def view(self, after=0):
        with self.cond:
            lines = self.lines[after:]
            return {"id": self.id, "target": self.target, "mode": self.mode, "stages": self.stages,
                    "full": self.full, "command": self.display, "status": self.status, "exit_code": self.exit_code,
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started)),
                    "elapsed": round((self.ended or time.time()) - self.started, 1),
                    "lines": lines, "next": after + len(lines)}


class Hub:
    def __init__(self, args):
        self.config = Path(args.config)
        self.repo = Path(args.repo).resolve()
        self.work = Path(args.work)
        self.runner = self.repo / RUNNER_REL
        self.allow_prod_apply = args.allow_prod_apply
        self.allowed_hosts = {"127.0.0.1", "localhost", "::1"} | set(args.allow_host or [])
        self.no_token = args.no_token
        self.launch_token = None if args.no_token else (secrets.token_urlsafe(24) if args.token in (None, "auto") else args.token)
        self.launch_used = False
        self.session = None
        self.wip = threading.Lock()
        self.active = None
        self.runs = {}
        self.lock = threading.Lock()
        self.tools_cache = (0.0, None)
        self.last_fit = {}  # target -> {"fits": bool, "at": ISO time}: the last dry-run's --fit answer

    # --- facts -------------------------------------------------------------------------------
    def env(self):
        """The environment every child process gets: no variable of the server's own (its token never
        reaches a child), a writable HOME for ssh's known hosts, and git told the mounted checkout is safe."""
        home = self.work / "home"
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(home),
                "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "ANSIBLE_FORCE_COLOR": "0", "NO_COLOR": "1",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(self.repo)}

    def commit(self):
        sha = os.environ.get("STARTER_HUB_COMMIT", "").strip()
        source = "STARTER_HUB_COMMIT"
        # The image bakes this file inside hosts/, so a checkout mounted over hosts/ hides it and is never named
        # after a commit it may not be.
        if not sha and (self.repo / "hosts/.starter-hub-commit").is_file():
            sha, source = (self.repo / "hosts/.starter-hub-commit").read_text().strip(), "baked into the image"
        if not sha:
            try:
                sha = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                                     timeout=10, env=self.env()).stdout.strip()
                source = "git checkout"
            except (OSError, subprocess.SubprocessError):
                sha = ""
        ok = bool(re.fullmatch(r"[0-9a-f]{40}", sha))
        return {"sha": sha if ok else None, "short": sha[:7] if ok else None, "source": source if ok else "unknown"}

    def central_hub_commit(self, commit):
        """The central-hub commit the image was built from (its STARTER_HUB_CENTRAL_HUB_COMMIT, D-0067 rule 3), and
        whether the hosts/ tree in use is that commit's: tree is pinned, other (a mounted checkout) or none (no pin)."""
        pin = os.environ.get("STARTER_HUB_CENTRAL_HUB_COMMIT", "").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", pin):
            return {"sha": None, "short": None, "tree": "none"}
        return {"sha": pin, "short": pin[:7], "tree": "pinned" if commit["sha"] == pin else "other"}

    def tools(self):
        stamp, cached = self.tools_cache
        if cached is not None and time.time() - stamp < 30:
            return cached
        out = []
        for name, required, argv in TOOLS:
            try:
                r = subprocess.run(argv, capture_output=True, text=True, timeout=15, env=self.env(), stdin=subprocess.DEVNULL)
                first = next((ln.strip() for ln in (r.stdout + "\n" + r.stderr).splitlines() if ln.strip()), "")
                out.append({"name": name, "required": required, "found": True, "version": redact(first)[:120]})
            except (OSError, subprocess.SubprocessError):
                out.append({"name": name, "required": required, "found": False, "version": None})
        self.tools_cache = (time.time(), out)
        return out

    def envs(self):
        return [t for t in TARGETS if (self.config / t / "rebuild.env").is_file()]

    def target_checks(self, target):
        checks = []

        def add(name, status, detail):
            checks.append({"name": name, "status": status, "detail": detail})

        env_dir = self.config / target
        env_file = env_dir / "rebuild.env"
        if not env_dir.is_dir():
            add("env folder", "fail", f"no folder {target}/ in the mounted config")
            return checks
        add("env folder", "ok", f"{target}/ is in the mounted config")
        if not env_file.is_file():
            add("rebuild.env", "fail", f"{target}/rebuild.env is missing")
            return checks
        mode = stat.S_IMODE(env_file.stat().st_mode)
        add("rebuild.env", "ok" if mode & 0o077 == 0 else "warn",
            "present, mode 0600" if mode & 0o077 == 0 else f"present, mode {mode:04o}: make it 0600")
        values = read_env_file(env_file)
        missing = [k for k in REQUIRED_ENV_KEYS if k not in values]
        add("required settings", "fail" if missing else "ok",
            ("not set: " + ", ".join(missing)) if missing else "every setting rebuild-k8s.sh needs is set")
        env_name = values.get("ENV_NAME")
        if env_name is not None and "ENV_NAME" in values:
            add("ENV_NAME", "ok" if env_name == target else "fail",
                f"ENV_NAME is {target}" if env_name == target else f"ENV_NAME is {env_name!r}, not {target}")
        for key in ("TFVARS", "TOFU_ENV", "INVENTORY"):
            if key not in values:
                continue
            v = values[key]
            if v is None:
                add(key, "warn", "set from another variable: checked by rebuild-k8s.sh at run time")
            else:
                add(key, "ok" if Path(v).exists() else "fail", "file found" if Path(v).exists() else "the file it names is missing")
        if values.get("TFSTATE"):
            parent = Path(values["TFSTATE"]).parent
            writable = parent.is_dir() and os.access(parent, os.W_OK)
            add("TFSTATE", "ok" if writable else "warn",
                "its folder is writable" if writable else "its folder is not writable: stage vms writes the OpenTofu state, "
                "so mount the state folder read-write")
        try:
            self.work.mkdir(parents=True, exist_ok=True)
            ok = os.access(self.work, os.W_OK)
        except OSError:
            ok = False
        add("work folder", "ok" if ok else "fail", "writable (run logs)" if ok else "not writable: mount a tmpfs there")
        return checks

    def confirm_phrase(self, target, mode):
        commit = self.commit()
        if target == "prod":
            if mode == "apply":
                return f"prod {commit['short']}" if commit["short"] else None
            return "prod"
        return target if mode == "apply" else None

    def preflight(self, target):
        commit = self.commit()
        mounted = self.config.is_dir() and any(self.config.iterdir())
        readonly = mounted and not os.access(self.config, os.W_OK)
        problems = []
        if not mounted:
            problems.append("no private config is mounted: start the container with -v <private-config>:/run/starter-hub/config:ro")
        elif not readonly:
            problems.append("the config is writable: mount it read-only (:ro)")
        runner_ok = self.runner.is_file()
        syntax_ok = False
        if runner_ok:
            try:
                syntax_ok = subprocess.run(["bash", "-n", str(self.runner)], capture_output=True, timeout=15,
                                           env=self.env()).returncode == 0
            except (OSError, subprocess.SubprocessError):
                syntax_ok = False
        tools = self.tools()
        checks = self.target_checks(target) if mounted else []
        tools_ok = all(t["found"] for t in tools if t["required"])
        ready = mounted and runner_ok and syntax_ok and tools_ok and not any(c["status"] == "fail" for c in checks)
        zone_file = self.config / "zone"
        zone = None
        if zone_file.is_file():
            z = zone_file.read_text().strip()
            zone = z if re.fullmatch(r"[a-z0-9.-]{1,200}", z) else None
        return {
            "config": {"mounted": mounted, "readonly": readonly, "envs": self.envs() if mounted else [], "problems": problems},
            "commit": commit,
            "central_hub_commit": self.central_hub_commit(commit),
            "runner": {"path": RUNNER_REL, "present": runner_ok, "syntax_ok": syntax_ok},
            "tools": tools,
            "target": {"name": target, "checks": checks, "ready": ready},
            "confirm": {m: self.confirm_phrase(target, m) for m in MODES},
            "allow_prod_apply": self.allow_prod_apply,
            "zone": zone,
            "active_run": self.active,
            "auth": "none (loopback only)" if self.no_token else "session",
        }

    # --- connections (read-only) -------------------------------------------------------------
    def http_get(self, url, header=None, cacert=None, insecure=False):
        """One GET with curl, the transport rebuild-k8s.sh uses: (status code or None, body, error text). A header
        goes to curl on stdin as its config (-K -), never in its arguments, so no process list shows it."""
        argv = ["curl", "-sS", "--max-time", str(CONNECT_TIMEOUT_S), "--proto", "=http,https", "-o", "-",
                "-w", "\n%{http_code}", "-K", "-"]
        if insecure:
            argv.append("-k")
        if cacert:
            argv += ["--cacert", cacert]
        argv.append(url)
        stdin = f'header = "{header}"\n' if header else ""
        try:
            r = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=CONNECT_TIMEOUT_S + 5,
                               env=self.env())
        except (OSError, subprocess.SubprocessError) as e:
            return None, "", type(e).__name__
        body, _, code = r.stdout.rpartition("\n")
        if r.returncode != 0 or not code.isdigit() or code == "000":
            return None, "", (r.stderr.strip().splitlines() or ["no answer"])[-1]
        return int(code), body, ""

    def connections(self, target):
        """Read-only checks of what a rebuild reaches first: the Proxmox API with the rebuild's own token, and the
        secrets store when rebuild.env names one. No value of a secret is returned or logged."""
        checks = []

        def add(name, status, detail):
            checks.append({"name": name, "status": status, "detail": detail})

        env_file = self.config / target / "rebuild.env"
        if not env_file.is_file():
            add("rebuild.env", "fail", f"no {target}/rebuild.env in the mounted config")
            return {"target": target, "checks": checks, "read_only": True}
        values = read_env_file(env_file)
        tofu_env = values.get("TOFU_ENV")
        if not tofu_env or not Path(tofu_env).is_file():
            add("Proxmox API", "fail", "TOFU_ENV does not name a file in the mounted config")
        else:
            px = read_env_file(Path(tofu_env))
            endpoint, api_token = px.get("PROXMOX_VE_ENDPOINT"), px.get("PROXMOX_VE_API_TOKEN")
            insecure = px.get("PROXMOX_VE_INSECURE") in ("true", "1")
            if not endpoint or urlsplit(endpoint).scheme not in ("http", "https") or not urlsplit(endpoint).hostname:
                add("Proxmox API", "fail", "TOFU_ENV sets no http(s) PROXMOX_VE_ENDPOINT")
            elif not api_token or not re.fullmatch(r"[A-Za-z0-9@!._:=-]+", api_token):
                add("Proxmox API", "fail", "TOFU_ENV sets no PROXMOX_VE_API_TOKEN in the user@realm!id=value shape")
            else:
                code, body, err = self.http_get(endpoint.rstrip("/") + "/api2/json/version",
                                                header=f"Authorization: PVEAPIToken={api_token}", insecure=insecure)
                note = " (certificate not checked: PROXMOX_VE_INSECURE)" if insecure else ""
                if code == 200:
                    try:
                        data = json.loads(body).get("data") or {}
                        version = re.sub(r"[^0-9A-Za-z.+~-]", "", str(data.get("version", "")))[:20]
                    except (ValueError, AttributeError):
                        version = ""
                    add("Proxmox API", "ok", f"reachable and the token is accepted: Proxmox VE {version or 'version not read'}{note}")
                elif code == 401:
                    add("Proxmox API", "fail", f"reachable, but the token was refused (401){note}")
                elif code is not None:
                    add("Proxmox API", "fail", f"reachable, answered HTTP {code}{note}")
                else:
                    add("Proxmox API", "fail", "not reachable: " + redact(err, (api_token,))[:200])
        addr = values.get("OPENBAO_ADDR")
        if "OPENBAO_ADDR" not in values or addr == "":
            add("OpenBao", "skip", "OPENBAO_ADDR is not set, so stage openbao is skipped")
        elif addr is None or urlsplit(addr).scheme not in ("http", "https"):
            add("OpenBao", "warn", "OPENBAO_ADDR is not a plain http(s) address: checked by rebuild-k8s.sh at run time")
        else:
            cacert = values.get("OPENBAO_CACERT")
            cacert = cacert if cacert and Path(cacert).is_file() else None
            code, _, err = self.http_get(addr.rstrip("/") + "/v1/sys/health", cacert=cacert)
            if code in OPENBAO_HEALTH:
                status, what = OPENBAO_HEALTH[code]
                add("OpenBao", status, f"reachable: {what} (sys/health {code})")
            elif code is not None:
                add("OpenBao", "fail", f"reachable, answered HTTP {code}")
            else:
                add("OpenBao", "fail", "not reachable: " + redact(err)[:200])
        return {"target": target, "checks": checks, "read_only": True}

    # --- dry-run preview (no process) -----------------------------------------------------------
    def preview(self, target, stages):
        """What a run of these stages would do, read from the script as text: the apply command, the stages in the
        script's order with what each does, the dry-run's read-only steps, what is never offered, what an apply needs,
        and the last --fit answer. Starts nothing."""
        known = parse_stages(self.runner)
        by_name = {s["name"]: s for s in known["stages"]}
        stages = stages or known["defaults"]
        bad = [s for s in stages if s not in by_name]
        if bad:
            return 400, {"error": "not a stage Starter-Hub may run: " + ", ".join(bad)}
        dev_only = [s for s in stages if by_name[s]["dev_only"]]
        if target != "dev" and dev_only:
            return 400, {"error": "dev-only stage on " + target + ": " + ", ".join(sorted(dev_only))}
        ordered = [s["name"] for s in known["stages"] if s["name"] in set(stages)]
        full = set(ordered) == set(known["defaults"])
        command = " ".join(["bash", RUNNER_REL, "<env-dir>"] + ([] if full else ["--only", ",".join(ordered)]))
        steps = ["syntax check: bash -n " + RUNNER_REL]
        if target == "dev":
            steps.append("fit check (read-only): " + RUNNER_REL + " <env-dir> --fit, the memory preflight with nothing stopped")
        steps.append("plan: the command below, printed, not run")
        groups = []
        for name in ordered:
            g = by_name[name]["group"]
            if not groups or groups[-1]["group"] != g:
                groups.append({"group": g, "stages": []})
            groups[-1]["stages"].append(name)
        if target == "prod":
            needs = ("off: start Starter-Hub with --allow-prod-apply, after the owner's typed go" if not self.allow_prod_apply
                     else f"typed confirmation '{self.confirm_phrase(target, 'apply') or 'unknown commit'}'")
        else:
            needs = f"typed confirmation '{self.confirm_phrase(target, 'apply')}'"
        return 200, {
            "target": target, "full": full, "command": command,
            "stages": [{k: by_name[n][k] for k in ("name", "order", "group", "description", "dev_only")} for n in ordered],
            "groups": groups, "dry_run_steps": steps, "never": known["excluded"], "apply_needs": needs,
            "last_fit": self.last_fit.get(target), "changes_nothing": True,
        }

    # --- runs ----------------------------------------------------------------------------------
    def validate(self, body):
        if not isinstance(body, dict):
            return 400, "the body must be a JSON object"
        unknown = set(body) - {"target", "mode", "stages", "confirm_target"}
        if unknown:
            return 400, "unknown field: " + ", ".join(sorted(unknown))
        target, mode = body.get("target", "dev"), body.get("mode", "dry-run")
        if target not in TARGETS:
            return 400, "target must be dev or prod"
        if mode not in MODES:
            return 400, "mode must be dry-run or apply"
        stages = body.get("stages")
        if not isinstance(stages, list) or not stages or len(stages) > 64:
            return 400, "stages must be a non-empty list"
        for s in stages:
            if not isinstance(s, str) or not STAGE_NAME.fullmatch(s):
                return 400, "a stage name is lowercase letters, digits and dashes only"
        if not self.runner.is_file():
            return 503, f"{RUNNER_REL} is missing"
        known = parse_stages(self.runner)
        names = [s["name"] for s in known["stages"]]
        bad = [s for s in stages if s not in names]
        if bad:
            return 400, "not a stage Starter-Hub may run: " + ", ".join(bad)
        dev_only = {s["name"] for s in known["stages"] if s["dev_only"]}
        if target != "dev" and set(stages) & dev_only:
            return 400, "dev-only stage on " + target + ": " + ", ".join(sorted(set(stages) & dev_only))
        ordered = [n for n in names if n in set(stages)]
        expected = self.confirm_phrase(target, mode)
        confirm = body.get("confirm_target")
        if target == "prod" and mode == "apply" and not self.allow_prod_apply:
            return 403, "apply on prod is off: start Starter-Hub with --allow-prod-apply, after the owner's typed go"
        if expected is None and target == "prod":
            return 400, "the pinned commit is unknown, so a prod apply can't be confirmed"
        if expected is not None and (not isinstance(confirm, str) or not hmac.compare_digest(confirm.strip(), expected)):
            return 400, f"confirm_target must be '{expected}' for {mode} on {target}"
        env_file = self.config / target / "rebuild.env"
        if not env_file.is_file():
            return 400, f"no {target}/rebuild.env in the mounted config"
        env_name = read_env_file(env_file).get("ENV_NAME")
        if env_name is not None and env_name != target:
            return 400, f"{target}/rebuild.env sets ENV_NAME {env_name!r}"
        full = set(ordered) == set(known["defaults"])
        return 200, (target, mode, ordered, full)

    def env_dir(self, target):
        """A writable env folder for rebuild-k8s.sh, mode 0700: its rebuild.env is a link to the read-only
        mounted file, its logs/ stay in the work folder. Nothing private is copied."""
        d = self.work / "env" / target
        (d / "logs").mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        link = d / "rebuild.env"
        src = self.config / target / "rebuild.env"
        if link.is_symlink() or link.exists():
            if not (link.is_symlink() and os.readlink(link) == str(src)):
                link.unlink()
        if not link.is_symlink():
            link.symlink_to(src)
        return d

    def plan(self, target, mode, stages, full):
        d = self.env_dir(target)
        apply_argv = ["bash", str(self.runner), str(d)] + ([] if full else ["--only", ",".join(stages)])
        shown = " ".join(["bash", RUNNER_REL, "<env-dir>"] + ([] if full else ["--only", ",".join(stages)]))
        if mode == "apply":
            return [apply_argv], shown
        steps = [["bash", "-n", str(self.runner)]]
        if target == "dev":
            steps.append(["bash", str(self.runner), str(d), "--fit"])
        return steps, shown

    def start(self, body):
        code, result = self.validate(body)
        if code != 200:
            return code, {"error": result}
        target, mode, stages, full = result
        if not self.wip.acquire(blocking=False):
            return 409, {"error": "a run is already active (one at a time)", "run_id": self.active}
        try:
            steps, shown = self.plan(target, mode, stages, full)
            run = Run(target, mode, stages, full, steps, shown)
            with self.lock:
                self.runs[run.id] = run
                for old in list(self.runs)[:-KEEP_RUNS]:
                    if self.runs[old].status != "running":
                        del self.runs[old]
                self.active = run.id
            threading.Thread(target=self.execute, args=(run,), daemon=True).start()
        except Exception as e:  # noqa: BLE001 - the lock must not stay held
            self.active = None
            self.wip.release()
            return 500, {"error": f"could not start: {type(e).__name__}"}
        return 201, run.view()

    def execute(self, run):
        secrets_ = (self.launch_token, self.session)
        status, code = "failed", None
        try:
            if run.mode == "dry-run":
                run.add("dry-run: nothing on the lab changes; read-only checks, then the command an apply would run", "sys")
            else:
                run.add(f"apply on {run.target}: {run.display}", "sys")
            code = 0
            for argv in run.steps:
                if run.cancel_requested:
                    break
                label = "syntax check: bash -n " + RUNNER_REL if argv[1] == "-n" else (
                    "fit check (read-only): " + RUNNER_REL + " <env-dir> --fit" if argv[-1] == "--fit" else None)
                if label:
                    run.add(label, "sys")
                run.proc = subprocess.Popen(argv, cwd=str(self.repo), env=self.env(), stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=False,
                                            start_new_session=True, text=True, errors="replace", bufsize=1)
                if run.cancel_requested:  # a cancel that came while this step was starting
                    os.killpg(run.proc.pid, signal.SIGTERM)
                stream = LineRedactor(secrets_)
                for line in run.proc.stdout:
                    run.add(line.rstrip("\n"), "out", redactor=stream)
                code = run.proc.wait()
                note = stream.finish()
                if note:
                    run.add(note, "sys")
                if argv[-1] == "--fit" and code in (0, 3) and not run.cancel_requested:
                    self.last_fit[run.target] = {"fits": code == 0,
                                                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
                if argv[-1] == "--fit" and code == 3:
                    run.add("fit: no. A full dev run's memory preflight would refuse now; the plan below still holds", "sys")
                    code = 0
                if code != 0:
                    break
                if argv[1] == "-n":
                    run.add("syntax check: ok", "sys")
            if run.cancel_requested:
                status = "cancelled"
                run.add(f"cancelled (exit {code})", "sys")
            elif code == 0:
                status = "passed"
                if run.mode == "dry-run":
                    run.add(f"plan: apply would run: {run.display}", "plan")
                    run.add("plan: stages in order: " + " ".join(run.stages), "plan")
                    if run.full:
                        run.add("plan: a full run (no --only): rebuild-k8s.sh adds its own env stages, as on the box", "plan")
                    run.add("plan: then hand-off: Argo CD syncs the apps from the repository; OpenBao serves their secrets", "plan")
                else:
                    run.add("hand-off: Argo CD now owns the apps; OpenBao in the cluster serves their secrets", "sys")
            else:
                run.add(f"failed (exit {code})", "sys")
        except Exception as e:  # noqa: BLE001 - a crash must still free the lock and say why
            run.add(f"starter-hub: the run stopped: {type(e).__name__}", "sys")
            status, code = "failed", code if code is not None else -1
        finally:
            run.finish(status, code)
            self.active = None
            self.wip.release()

    def cancel(self, run_id):
        run = self.runs.get(run_id)
        if run is None:
            return 404, {"error": "no such run"}
        if run.status != "running":
            return 409, {"error": f"the run is {run.status}"}
        run.cancel_requested = True
        proc = run.proc
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            run.add("cancel: SIGTERM sent to the run's process group", "sys")

            def escalate():
                time.sleep(CANCEL_GRACE_S)
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    run.add(f"cancel: still running after {CANCEL_GRACE_S}s, SIGKILL sent", "sys")
            threading.Thread(target=escalate, daemon=True).start()
        return 202, run.view(len(run.lines))


class Handler(BaseHTTPRequestHandler):
    server_version = "starter-hub"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    hub: Hub = None  # set in main

    def log_message(self, fmt, *args):  # one short line per request, never a query string (it may hold the token)
        sys.stderr.write(f"starter-hub: {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")

    # --- plumbing --------------------------------------------------------------------------------
    def send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if not ctype.endswith("charset=utf-8") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def host_ok(self):
        host = self.headers.get("Host", "")
        name = re.sub(r":\d+$", "", host).strip("[]")
        return name in self.hub.allowed_hosts

    def authed(self):
        if self.hub.no_token:
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        value = cookie["sh_session"].value if "sh_session" in cookie else ""
        return bool(self.hub.session) and hmac.compare_digest(value, self.hub.session)

    def origin_ok(self):
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).hostname not in self.hub.allowed_hosts:
            return False
        return self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")

    def guard(self, need_auth=True):
        if not self.host_ok():
            self.send(421, {"error": "unknown Host header: open Starter-Hub on 127.0.0.1 or localhost"})
            return False
        if need_auth and not self.authed():
            self.send(401, {"error": "sign in with the launch URL printed when Starter-Hub started"})
            return False
        return True

    # --- routes ------------------------------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        path = url.path
        if path == "/healthz":
            if self.guard(need_auth=False):
                self.send(200, "ok\n", "text/plain")
            return
        if path == "/":
            if not self.guard(need_auth=False):
                return
            token = (q.get("token") or [""])[0]
            if not self.authed():
                hub = self.hub
                if token and hub.launch_token and not hub.launch_used and hmac.compare_digest(token, hub.launch_token):
                    hub.launch_used = True
                    hub.session = secrets.token_urlsafe(32)
                    self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie":
                              f"sh_session={hub.session}; HttpOnly; SameSite=Strict; Path=/"})
                    return
                self.send(401, "Starter-Hub: open the one-time launch URL printed when it started. A used or wrong "
                          "token is refused; restart Starter-Hub for a new one.\n", "text/plain")
                return
            nonce = secrets.token_urlsafe(16)
            html = (HERE / "ui.html").read_text(encoding="utf-8").replace("{{NONCE}}", nonce)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                   "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.send(200, html, "text/html", {"Content-Security-Policy": csp})
            return
        if not path.startswith("/api/"):
            self.send(404, {"error": "not found"})
            return
        if not self.guard():
            return
        if path == "/api/preflight":
            target = (q.get("target") or ["dev"])[0]
            if target not in TARGETS:
                self.send(400, {"error": "target must be dev or prod"})
                return
            self.send(200, self.hub.preflight(target))
        elif path in ("/api/connections", "/api/plan"):
            target = (q.get("target") or ["dev"])[0]
            if target not in TARGETS:
                self.send(400, {"error": "target must be dev or prod"})
                return
            if not self.hub.runner.is_file():
                self.send(503, {"error": f"{RUNNER_REL} is missing"})
                return
            if path == "/api/connections":
                self.send(200, self.hub.connections(target))
                return
            raw = (q.get("stages") or [""])[0]
            stages = [x for x in raw.split(",") if x]
            if len(stages) > 64 or not all(STAGE_NAME.fullmatch(x) for x in stages):
                self.send(400, {"error": "a stage name is lowercase letters, digits and dashes only"})
                return
            code, out = self.hub.preview(target, stages)
            self.send(code, out)
        elif path == "/api/stages":
            if not self.hub.runner.is_file():
                self.send(503, {"error": f"{RUNNER_REL} is missing"})
                return
            out = parse_stages(self.hub.runner)
            out.update({"runner": RUNNER_REL, "handoff": HANDOFF})
            self.send(200, out)
        elif path == "/api/runs":
            with self.hub.lock:
                runs = [r.view(len(r.lines)) for r in self.hub.runs.values()]
            self.send(200, {"runs": runs, "active_run": self.hub.active})
        elif m := re.fullmatch(r"/api/runs/([0-9a-f]{12})", path):
            run = self.hub.runs.get(m.group(1))
            if run is None:
                self.send(404, {"error": "no such run"})
                return
            try:
                after = max(0, int((q.get("after") or ["0"])[0]))
            except ValueError:
                after = 0
            self.send(200, run.view(after))
        elif m := re.fullmatch(r"/api/runs/([0-9a-f]{12})/events", path):
            self.events(m.group(1), q)
        else:
            self.send(404, {"error": "not found"})

    def events(self, run_id, q):
        """Server-sent events: one `line` event per log line, then one `end` event with the run's status."""
        run = self.hub.runs.get(run_id)
        if run is None:
            self.send(404, {"error": "no such run"})
            return
        try:
            n = max(0, int((q.get("after") or ["0"])[0]))
        except ValueError:
            n = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                with run.cond:
                    if n >= len(run.lines) and run.status == "running":
                        run.cond.wait(timeout=15)
                    lines, done = run.lines[n:], run.status != "running"
                for line in lines:
                    self.wfile.write(f"event: line\ndata: {json.dumps(line)}\n\n".encode())
                n += len(lines)
                if done and n >= len(run.lines):
                    end = {"status": run.status, "exit_code": run.exit_code, "elapsed": run.view(n)["elapsed"]}
                    self.wfile.write(f"event: end\ndata: {json.dumps(end)}\n\n".encode())
                    self.wfile.flush()
                    return
                if not lines:
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.guard():
            return
        if not self.origin_ok():
            self.send(403, {"error": "cross-site request refused"})
            return
        if path == "/api/runs":
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self.send(415, {"error": "send application/json"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self.send(413, {"error": "body too large"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except (ValueError, UnicodeDecodeError):
                self.send(400, {"error": "the body is not JSON"})
                return
            code, out = self.hub.start(body)
            self.send(code, out)
        elif m := re.fullmatch(r"/api/runs/([0-9a-f]{12})/cancel", path):
            code, out = self.hub.cancel(m.group(1))
            self.send(code, out)
        else:
            self.send(404, {"error": "not found"})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Starter-Hub: inspect, check, dry-run and run hosts/rebuild-k8s.sh")
    ap.add_argument("--host", default=os.environ.get("STARTER_HUB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("STARTER_HUB_PORT", "8088")))
    tok = ap.add_mutually_exclusive_group()
    tok.add_argument("--token", help="the launch token, or auto for a random one")
    tok.add_argument("--no-token", action="store_true", help="no sign-in; a loopback bind only")
    ap.add_argument("--config", default=os.environ.get("STARTER_HUB_CONFIG", "/run/starter-hub/config"))
    ap.add_argument("--repo", default=os.environ.get("STARTER_HUB_REPO", "/opt/central-hub"))
    ap.add_argument("--work", default=os.environ.get("STARTER_HUB_WORK", "/run/starter-hub/work"))
    ap.add_argument("--allow-prod-apply", action="store_true")
    ap.add_argument("--allow-host", action="append", help="another Host header name to accept")
    args = ap.parse_args(argv)

    loopback = is_loopback(args.host)
    if not loopback and args.no_token:
        print("starter-hub: refused: --no-token is for a loopback bind only", file=sys.stderr)
        return 2
    if not loopback and not args.token:
        print(f"starter-hub: refused: binding {args.host} (not loopback) needs an explicit --token <value>|auto",
              file=sys.stderr)
        return 2
    if args.token and args.token != "auto" and len(args.token) < 16:
        print("starter-hub: refused: a --token value needs at least 16 characters", file=sys.stderr)
        return 2

    hub = Hub(args)
    Handler.hub = hub
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    shown = "127.0.0.1" if not loopback or args.host == "localhost" else (f"[{args.host}]" if ":" in args.host else args.host)
    print(f"starter-hub: listening on {args.host}:{port}", flush=True)
    if hub.launch_token:
        print(f"starter-hub: open http://{shown}:{port}/?token={hub.launch_token} (one-time)", flush=True)
    else:
        print(f"starter-hub: open http://{shown}:{port}/ (no sign-in: loopback only)", flush=True)

    def stop(*_):
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    if hub.active and hub.runs.get(hub.active) and hub.runs[hub.active].proc:
        try:
            os.killpg(hub.runs[hub.active].proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
