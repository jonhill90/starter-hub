#!/usr/bin/env python3
# Moved here from jonhill90/central-hub's .github/hosts-check/tests/ by plain copy (central-hub D-0067 rule 4), adapted
# to this repository's layout: server.py and ui.html at its root, central-hub's hosts/ from a checkout at the pinned
# commit (CENTRAL_HUB_ROOT, default .central-hub/; the cases that read it skip without one).
"""Starter-Hub (server.py, central-hub's docs/specs/0014-starter-hub-day0-bootstrap-container.md) against a stub
rebuild-k8s.sh: preflight with and without a mounted config, the stage list read from the real script, the bind and
sign-in rules, the allowlist (unknown stage, shell characters, teardown, apply without confirmation, prod), one run at
a time (409), a real dry-run and apply with redacted output, a failed stage's exit code, SIGTERM cancel, the event
stream, the read-only connection check against a stand-in Proxmox API and OpenBao on loopback (GET only, the token
never returned), the dry-run preview and its last fit answer, the page (no outside URL) and the Containerfile's pins, among them the
one central-hub commit it fetches.
Standard library and curl only, no network beyond loopback, no lab.
Usage: [CENTRAL_HUB_ROOT=<central-hub checkout>] python3 -I -m unittest tests/test_starter_hub.py [-v]
"""
import http.client
import importlib.util
import json
import os
import threading
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server.py"
CENTRAL_HUB = Path(os.environ.get("CENTRAL_HUB_ROOT") or ROOT / ".central-hub").resolve()
PINNED = re.search(r"(?m)^ARG CENTRAL_HUB_COMMIT=(\S+)$", (ROOT / "Containerfile").read_text()).group(1)
needs_central_hub = unittest.skipUnless((CENTRAL_HUB / "hosts/rebuild-k8s.sh").is_file(),
                                        f"no central-hub checkout at {CENTRAL_HUB} (set CENTRAL_HUB_ROOT)")
COMMIT = "0123456789abcdef0123456789abcdef01234567"

STUB = r"""#!/usr/bin/env bash
# Stub of hosts/rebuild-k8s.sh: the same argument, stage-list and log-line shapes, no lab.
set -euo pipefail
default_stages="vms cluster storage gitops apps checks"
env_dir=$1; shift
mkdir -p "$env_dir/logs"
printf '%s\n' "$@" > "$env_dir/logs/argv"
only=""; fit=false
while [ $# -gt 0 ]; do
  case $1 in
    --only) shift; only=${1:-} ;;
    --fit) fit=true ;;
    --teardown) echo "teardown must never be passed"; exit 9 ;;
    *) echo "unknown argument: $1"; exit 1 ;;
  esac
  shift
done
[ -f "$env_dir/rebuild.env" ] || { echo "rebuild: $env_dir/rebuild.env is missing"; exit 1; }
[ "$(stat -c %a "$env_dir" 2>/dev/null || stat -f %Lp "$env_dir")" = 700 ] || { echo "rebuild: env dir must be 0700"; exit 1; }
# shellcheck source=/dev/null
. "$env_dir/rebuild.env"
trap 'echo "stub: got SIGTERM"; exit 143' TERM
if $fit; then echo "fit: ${STUB_FIT:-yes}"; [ "${STUB_FIT:-yes}" = yes ] && exit 0; exit 3; fi

run_stage() {
  case $1 in
    preflight)
      [ "$ENV_NAME" = dev ] || { echo "the memory preflight runs on dev only"; return 1; }
      echo "preflight ok" ;;
    teardown) echo teardown ;;
    vms) echo "tofu: PROXMOX_VE_API_TOKEN=iac@pve!apply=0f0e0d0c-0b0a-0908-0706-050403020100 token=abc123secretvalue" ;;
    cluster) echo "ok: [c1-cp-1] 10.1.2.3 node1.example-tail.ts.net" ;;
    storage) echo "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlLXg" ;;
    gitops) echo "gitops: password: hunter2hunter2"
      if [ -n "${STUB_PEM:-}" ]; then
        printf '%s\n' "-----BEGIN OPENSSH PRIVATE KEY-----" "b3BlbnNzaC1rZXktdjEAAAAA" "-----END OPENSSH PRIVATE KEY-----" "gitops: after the key"
      fi ;;
    apps) if [ -n "${STUB_SLEEP:-}" ]; then echo "apps: waiting"; sleep "$STUB_SLEEP" & wait $!; fi; echo "apps: Synced" ;;
    checks) echo "checks"; [ "${STUB_FAIL:-}" != checks ] ;;
    *) echo "unknown stage: $1"; return 1 ;;
  esac
}

stages=${only//,/ }
[ -n "$stages" ] || stages=$default_stages
for s in $stages; do
  echo "$(date -u +%FT%TZ) $s start"
  set +e
  (set -e; run_stage "$s")
  rc=$?
  set -e
  echo "$(date -u +%FT%TZ) $s end rc=$rc 0s"
  [ "$rc" -eq 0 ] || { echo "rebuild: stage $s failed" >&2; exit "$rc"; }
done
echo "rebuild: all stages passed"
"""

# A Proxmox-shaped API token with a made-up value, for the stand-in only.
STANDIN_PVE_TOKEN = "ci@pve!starter=0f0e0d0c-0b0a-0908-0706-050403020100"


class StandIn:
    """A stand-in Proxmox API and OpenBao on a free loopback port: GET /api2/json/version answers 200 with the right
    PVEAPIToken header and 401 otherwise; GET /v1/sys/health answers `health`. Every request is recorded."""

    def __init__(self):
        self.calls, self.health = [], 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self):
                outer.calls.append((self.command, self.path, self.headers.get("Authorization", "")))
                if self.command == "GET" and self.path == "/api2/json/version":
                    ok = self.headers.get("Authorization") == f"PVEAPIToken={STANDIN_PVE_TOKEN}"
                    code, body = (200, {"data": {"version": "9.1.2", "release": "9.1"}}) if ok else (401, {"data": None})
                elif self.command == "GET" and self.path == "/v1/sys/health":
                    code, body = outer.health, {"sealed": outer.health == 503}
                else:
                    code, body = 405, {}
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = answer

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


TOOL = """#!/bin/sh
echo "{name} stub 1.0"
"""


def load_server():
    spec = importlib.util.spec_from_file_location("starter_hub_server", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Hub:
    """One server.py process on a free loopback port."""

    def __init__(self, args, env):
        self.proc = subprocess.Popen([sys.executable, "-I", str(SERVER), "--port", "0", *args], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.lines = []
        deadline = time.time() + 15
        self.port = None
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                break
            self.lines.append(line.strip())
            m = re.search(r"listening on [^ ]+:(\d+)$", line.strip())
            if m:
                self.port = int(m.group(1))
            if "open http" in line:
                break
        if self.port is None:
            raise RuntimeError("server did not start: " + " | ".join(self.lines))
        m = re.search(r"\?token=(\S+)", " ".join(self.lines))
        self.token = m.group(1) if m else None
        self.cookie = None

    def req(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"Host": f"127.0.0.1:{self.port}"}
        if self.cookie:
            h["Cookie"] = self.cookie
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        if raw:
            return r.status, r, data
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data.decode()

    def wait(self, run_id, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, run = self.req("GET", f"/api/runs/{run_id}")
            if run["status"] != "running":
                return run
            time.sleep(0.2)
        raise AssertionError(f"run {run_id} still running after {timeout}s")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()


class StarterHubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="starter-hub-test."))
        cls.repo = cls.tmp / "repo"
        (cls.repo / "hosts").mkdir(parents=True)
        runner = cls.repo / "hosts/rebuild-k8s.sh"
        runner.write_text(STUB)
        runner.chmod(0o755)
        cls.bin = cls.tmp / "bin"
        cls.bin.mkdir()
        for name in ("ansible-playbook", "tofu", "ssh"):
            (cls.bin / name).write_text(TOOL.format(name=name))
            (cls.bin / name).chmod(0o755)
        cls.config = cls.tmp / "config"
        for env in ("dev", "prod"):
            d = cls.config / env
            d.mkdir(parents=True)
            for f in ("k8s.tfvars", "tofu.env", "inventory.yml"):
                (d / f).write_text("# stub\n")
        (cls.config / "zone").write_text("example.com\n")
        cls.set_env("dev")
        cls.set_env("prod")
        cls.empty = cls.tmp / "empty-config"
        cls.empty.mkdir()
        cls.env = {"PATH": f"{cls.bin}:/usr/local/bin:/usr/bin:/bin", "STARTER_HUB_COMMIT": COMMIT,
                   "STARTER_HUB_REPO": str(cls.repo), "STARTER_HUB_WORK": str(cls.tmp / "work"),
                   "STARTER_HUB_CONFIG": str(cls.config), "LANG": "C.UTF-8"}
        cls.hub = Hub(["--no-token"], cls.env)
        os.chmod(cls.config, 0o555)

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        os.chmod(cls.config, 0o755)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def set_env(cls, env, extra=""):
        d = cls.config / env
        restore = stat.S_IMODE(cls.config.stat().st_mode)
        os.chmod(cls.config, 0o755)
        f = d / "rebuild.env"
        if f.exists():
            f.chmod(0o600)
        f.write_text(f"ENV_NAME={env}\nVM_ID_MIN=250\nVM_ID_MAX=257\nTFVARS={d}/k8s.tfvars\nTFSTATE={cls.tmp}/state/{env}.tfstate\n"
                     f"TOFU_ENV={d}/tofu.env\nINVENTORY={d}/inventory.yml\n{extra}")
        f.chmod(0o600)
        (cls.tmp / "state").mkdir(exist_ok=True)
        os.chmod(cls.config, restore)

    @classmethod
    def set_file(cls, path, text):
        restore = stat.S_IMODE(cls.config.stat().st_mode)
        os.chmod(cls.config, 0o755)
        path.write_text(text)
        os.chmod(cls.config, restore)

    def setUp(self):
        self.set_env("dev")
        self.set_file(self.config / "dev/tofu.env", "# stub\n")

    def run_ok(self, body, status="passed"):
        code, run = self.hub.req("POST", "/api/runs", body)
        self.assertEqual(code, 201, run)
        return self.hub.wait(run["id"])

    def texts(self, run):
        return [ln["text"] for ln in run["lines"]]

    # --- bind and sign-in ------------------------------------------------------------------
    def test_refuses_non_loopback_without_token(self):
        for args in (["--host", "0.0.0.0"], ["--host", "0.0.0.0", "--no-token"], ["--host", "0.0.0.0", "--token", "short"]):
            r = subprocess.run([sys.executable, "-I", str(SERVER), "--port", "0", *args], env=self.env,
                               capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("refused", r.stderr)

    def test_one_time_token_and_session(self):
        hub = Hub([], self.env)
        try:
            self.assertTrue(hub.token)
            self.assertEqual(hub.req("GET", "/api/stages")[0], 401)
            self.assertEqual(hub.req("GET", "/?token=wrong-token-value")[0], 401)
            code, r, _ = hub.req("GET", f"/?token={hub.token}", raw=True)
            self.assertEqual(code, 303)
            cookie = r.getheader("Set-Cookie")
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)
            self.assertEqual(hub.req("GET", f"/?token={hub.token}")[0], 401, "the launch token works once")
            hub.cookie = cookie.split(";")[0]
            self.assertEqual(hub.req("GET", "/api/stages")[0], 200)
            self.assertEqual(hub.req("GET", "/")[0], 200)
        finally:
            hub.stop()

    def test_host_origin_and_content_type(self):
        self.assertEqual(self.hub.req("GET", "/api/stages", headers={"Host": "evil.example.com"})[0], 421)
        body = {"target": "dev", "mode": "dry-run", "stages": ["vms"]}
        self.assertEqual(self.hub.req("POST", "/api/runs", body, headers={"Origin": "https://evil.example.com"})[0], 403)
        self.assertEqual(self.hub.req("POST", "/api/runs", body, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.hub.req("POST", "/api/runs", json.dumps(body), headers={"Content-Type": "text/plain"})[0], 415)

    # --- preflight and stages --------------------------------------------------------------------
    def test_preflight_missing_config(self):
        env = dict(self.env, STARTER_HUB_CONFIG=str(self.empty))
        hub = Hub(["--no-token"], env)
        try:
            code, p = hub.req("GET", "/api/preflight?target=dev")
            self.assertEqual(code, 200)
            self.assertFalse(p["config"]["mounted"])
            self.assertFalse(p["target"]["ready"])
            self.assertTrue(any("no private config is mounted" in m for m in p["config"]["problems"]))
        finally:
            hub.stop()

    def test_preflight_mounted_config(self):
        code, p = self.hub.req("GET", "/api/preflight?target=dev")
        self.assertEqual(code, 200)
        self.assertTrue(p["config"]["mounted"])
        if os.geteuid() != 0:
            self.assertTrue(p["config"]["readonly"])
        self.assertEqual(p["config"]["envs"], ["dev", "prod"])
        self.assertEqual(p["commit"]["sha"], COMMIT)
        tools = {t["name"]: t for t in p["tools"]}
        for name in ("bash", "ansible-playbook", "tofu", "ssh"):
            self.assertTrue(tools[name]["found"], name)
        self.assertIn("stub", tools["tofu"]["version"])
        self.assertTrue(p["runner"]["syntax_ok"])
        self.assertTrue(p["target"]["ready"], p["target"]["checks"])
        self.assertEqual(p["confirm"], {"dry-run": None, "apply": "dev"})
        self.assertEqual(p["zone"], "example.com")
        code, p = self.hub.req("GET", "/api/preflight?target=prod")
        self.assertEqual(p["confirm"], {"dry-run": "prod", "apply": "prod " + COMMIT[:7]})
        self.assertFalse(p["allow_prod_apply"])
        self.assertEqual(self.hub.req("GET", "/api/preflight?target=staging")[0], 400)

    def test_preflight_central_hub_pin(self):
        _, p = self.hub.req("GET", "/api/preflight?target=dev")
        self.assertEqual(p["central_hub_commit"], {"sha": None, "short": None, "tree": "none"})
        for pin, tree in ((COMMIT, "pinned"), ("f" * 40, "other"), ("main", "none")):
            hub = Hub(["--no-token"], dict(self.env, STARTER_HUB_CENTRAL_HUB_COMMIT=pin))
            try:
                _, p = hub.req("GET", "/api/preflight?target=dev")
                want = {"sha": pin, "short": pin[:7], "tree": tree} if tree != "none" else {"sha": None, "short": None, "tree": "none"}
                self.assertEqual(p["central_hub_commit"], want, pin)
                self.assertEqual(p["commit"]["sha"], COMMIT)
            finally:
                hub.stop()

    def test_baked_commit_inside_hosts(self):
        """The image's baked commit is read from hosts/.starter-hub-commit, so a checkout mounted over hosts/ hides it."""
        env = {k: v for k, v in self.env.items() if k != "STARTER_HUB_COMMIT"}
        baked = self.repo / "hosts/.starter-hub-commit"
        baked.write_text(COMMIT + "\n")
        try:
            hub = Hub(["--no-token"], dict(env, STARTER_HUB_CENTRAL_HUB_COMMIT=COMMIT))
            try:
                _, p = hub.req("GET", "/api/preflight?target=dev")
                self.assertEqual(p["commit"], {"sha": COMMIT, "short": COMMIT[:7], "source": "baked into the image"})
                self.assertEqual(p["central_hub_commit"]["tree"], "pinned")
            finally:
                hub.stop()
        finally:
            baked.unlink()

    def test_preflight_env_name_mismatch(self):
        self.set_env("dev", "ENV_NAME=prod\n")
        _, p = self.hub.req("GET", "/api/preflight?target=dev")
        self.assertFalse(p["target"]["ready"])
        self.assertTrue(any(c["name"] == "ENV_NAME" and c["status"] == "fail" for c in p["target"]["checks"]))

    def test_stages_from_stub(self):
        code, s = self.hub.req("GET", "/api/stages")
        self.assertEqual(code, 200)
        self.assertEqual(s["defaults"], ["vms", "cluster", "storage", "gitops", "apps", "checks"])
        names = [x["name"] for x in s["stages"]]
        self.assertEqual(names, ["vms", "cluster", "storage", "gitops", "apps", "checks", "preflight"])
        self.assertNotIn("teardown", names)
        self.assertEqual([x["name"] for x in s["stages"] if x["dev_only"]], ["preflight"])

    @needs_central_hub
    def test_stages_from_real_script(self):
        mod = load_server()
        out = mod.parse_stages(CENTRAL_HUB / "hosts/rebuild-k8s.sh")
        line = re.search(r'^default_stages="([^"]+)"', (CENTRAL_HUB / "hosts/rebuild-k8s.sh").read_text(), re.M).group(1)
        self.assertEqual(out["defaults"], line.split())
        names = [x["name"] for x in out["stages"]]
        self.assertEqual(names[:len(out["defaults"])], out["defaults"])
        self.assertNotIn("teardown", names)
        dev_only = {x["name"] for x in out["stages"] if x["dev_only"]}
        self.assertTrue({"preflight", "dev-ca", "identity-keycloak", "panels"} <= dev_only, dev_only)
        self.assertFalse(dev_only & set(out["defaults"]))

    # --- the allowlist ---------------------------------------------------------------------------
    def test_allowlist_refusals(self):
        cases = [
            ({"target": "dev", "mode": "dry-run", "stages": ["nope"]}, 400, "not a stage"),
            ({"target": "dev", "mode": "dry-run", "stages": ["vms; rm -rf /"]}, 400, "lowercase"),
            ({"target": "dev", "mode": "dry-run", "stages": ["$(id)"]}, 400, "lowercase"),
            ({"target": "dev", "mode": "dry-run", "stages": ["vms`id`"]}, 400, "lowercase"),
            ({"target": "dev", "mode": "dry-run", "stages": ["teardown"]}, 400, "not a stage"),
            ({"target": "dev", "mode": "dry-run", "stages": []}, 400, "non-empty"),
            ({"target": "dev", "mode": "dry-run", "stages": "vms"}, 400, "non-empty"),
            ({"target": "dev", "mode": "dry-run", "stages": ["vms"], "command": "id"}, 400, "unknown field"),
            ({"target": "dev; id", "mode": "dry-run", "stages": ["vms"]}, 400, "target"),
            ({"target": "dev", "mode": "yolo", "stages": ["vms"]}, 400, "mode"),
            ({"target": "dev", "mode": "apply", "stages": ["vms"]}, 400, "confirm_target"),
            ({"target": "dev", "mode": "apply", "stages": ["vms"], "confirm_target": "prod"}, 400, "confirm_target"),
            ({"target": "prod", "mode": "dry-run", "stages": ["vms"]}, 400, "confirm_target must be 'prod'"),
            ({"target": "prod", "mode": "dry-run", "stages": ["preflight"], "confirm_target": "prod"}, 400, "dev-only"),
            ({"target": "prod", "mode": "apply", "stages": ["vms"], "confirm_target": "prod " + COMMIT[:7]}, 403, "--allow-prod-apply"),
        ]
        for body, code, words in cases:
            got, out = self.hub.req("POST", "/api/runs", body)
            self.assertEqual(got, code, (body, out))
            self.assertIn(words, out["error"], body)
        self.assertEqual(self.hub.req("POST", "/api/runs", "{not json")[0], 415)
        self.assertEqual(self.hub.req("POST", "/api/runs", b"{not json", headers={"Content-Type": "application/json"})[0], 400)
        _, runs = self.hub.req("GET", "/api/runs")
        self.assertIsNone(runs["active_run"])

    def test_no_shell_in_server(self):
        src = SERVER.read_text()
        self.assertNotIn("shell=True", src)
        self.assertNotIn("os.system", src)
        self.assertNotIn("os.popen", src)
        self.assertEqual(src.count("subprocess.Popen("), 1)

    # --- runs ----------------------------------------------------------------------------------
    def test_dry_run_changes_nothing(self):
        argv_file = self.tmp / "work/env/dev/logs/argv"
        run = self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["cluster", "vms"]})
        self.assertEqual(run["status"], "passed", self.texts(run))
        self.assertEqual(run["exit_code"], 0)
        t = "\n".join(self.texts(run))
        self.assertIn("syntax check: ok", t)
        self.assertIn("fit: yes", t)
        self.assertIn("plan: apply would run: bash hosts/rebuild-k8s.sh <env-dir> --only vms,cluster", t)
        self.assertNotIn(" start", t)
        self.assertEqual(argv_file.read_text().split(), ["--fit"])

    def test_dry_run_fit_no_is_a_note(self):
        self.set_env("dev", "STUB_FIT=no\n")
        run = self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        self.assertEqual(run["status"], "passed")
        self.assertTrue(any(x.startswith("fit: no. ") for x in self.texts(run)))

    def test_prod_dry_run_needs_only_typed_prod(self):
        run = self.run_ok({"target": "prod", "mode": "dry-run", "stages": ["vms"], "confirm_target": "prod"})
        self.assertEqual(run["status"], "passed")
        self.assertNotIn("fit", " ".join(self.texts(run)).replace("fit check", ""))

    def test_apply_streams_and_redacts(self):
        run = self.run_ok({"target": "dev", "mode": "apply", "stages": ["storage", "vms", "cluster", "gitops"],
                           "confirm_target": "dev"})
        self.assertEqual(run["status"], "passed", self.texts(run))
        self.assertEqual(run["exit_code"], 0)
        self.assertEqual(run["command"], "bash hosts/rebuild-k8s.sh <env-dir> --only vms,cluster,storage,gitops")
        t = "\n".join(self.texts(run))
        for s in ("vms", "cluster", "storage", "gitops"):
            self.assertRegex(t, rf"{s} start")
            self.assertRegex(t, rf"{s} end rc=0")
        self.assertIn("rebuild: all stages passed", t)
        for leaked in ("abc123secretvalue", "0f0e0d0c-0b0a", "10.1.2.3", "ts.net", "eyJhbGci", "hunter2"):
            self.assertNotIn(leaked, t)
        self.assertIn("<redacted", t)
        self.assertIn("<ip>", t)
        self.assertIn("<tailnet-name>", t)
        env_dir = self.tmp / "work/env/dev"
        self.assertEqual(stat.S_IMODE(env_dir.stat().st_mode), 0o700)
        self.assertTrue((env_dir / "rebuild.env").is_symlink())
        self.assertEqual((env_dir / "logs/argv").read_text().split(), ["--only", "vms,cluster,storage,gitops"])
        # the cursor returns only newer lines
        _, part = self.hub.req("GET", f"/api/runs/{run['id']}?after={run['next'] - 2}")
        self.assertEqual(len(part["lines"]), 2)

    def test_multi_line_private_key_is_redacted(self):
        self.set_env("dev", "STUB_PEM=1\n")
        run = self.run_ok({"target": "dev", "mode": "apply", "stages": ["gitops"], "confirm_target": "dev"})
        self.assertEqual(run["status"], "passed", self.texts(run))
        _, _, events = self.hub.req("GET", f"/api/runs/{run['id']}/events", raw=True)
        for captured in ("\n".join(self.texts(run)), json.dumps(run), events.decode()):
            self.assertNotIn("b3BlbnNzaC1rZXktdjEAAAAA", captured)
            self.assertNotIn("END OPENSSH PRIVATE KEY", captured)
            self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", captured)
        t = self.texts(run)
        self.assertEqual(t.count("<redacted private key>"), 1)
        self.assertIn("gitops: after the key", t, "output after the key is kept")
        self.assertTrue(any("gitops end rc=0" in x for x in t))

    def test_full_default_list_runs_without_only(self):
        run = self.run_ok({"target": "dev", "mode": "apply", "confirm_target": "dev",
                           "stages": ["vms", "cluster", "storage", "gitops", "apps", "checks"]})
        self.assertEqual(run["status"], "passed", self.texts(run))
        self.assertTrue(run["full"])
        self.assertEqual((self.tmp / "work/env/dev/logs/argv").read_text().strip(), "")

    def test_failed_stage_exit_code(self):
        self.set_env("dev", "STUB_FAIL=checks\n")
        run = self.run_ok({"target": "dev", "mode": "apply", "stages": ["checks"], "confirm_target": "dev"})
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["exit_code"], 1)
        self.assertTrue(any("checks end rc=1" in x for x in self.texts(run)))

    def test_one_run_at_a_time_and_cancel(self):
        self.set_env("dev", "STUB_SLEEP=60\n")
        code, run = self.hub.req("POST", "/api/runs", {"target": "dev", "mode": "apply", "stages": ["apps"], "confirm_target": "dev"})
        self.assertEqual(code, 201, run)
        deadline = time.time() + 15
        while time.time() < deadline:
            _, cur = self.hub.req("GET", f"/api/runs/{run['id']}")
            if any("apps: waiting" in x for x in self.texts(cur)):
                break
            time.sleep(0.1)
        code, busy = self.hub.req("POST", "/api/runs", {"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        self.assertEqual(code, 409)
        self.assertEqual(busy["run_id"], run["id"])
        code, _ = self.hub.req("POST", f"/api/runs/{run['id']}/cancel", "{}", headers={"Content-Type": "application/json"})
        self.assertEqual(code, 202)
        t0 = time.time()
        done = self.hub.wait(run["id"], timeout=20)
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(done["status"], "cancelled")
        t = "\n".join(self.texts(done))
        self.assertIn("SIGTERM sent", t)
        self.assertIn("stub: got SIGTERM", t)
        self.assertEqual(self.hub.req("POST", f"/api/runs/{run['id']}/cancel", "{}")[0], 409)
        self.assertEqual(self.hub.req("POST", "/api/runs/000000000000/cancel", "{}")[0], 404)
        self.set_env("dev")
        again = self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        self.assertEqual(again["status"], "passed", "the lock is free after a cancel")

    def test_event_stream(self):
        run = self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        code, r, data = self.hub.req("GET", f"/api/runs/{run['id']}/events", raw=True)
        self.assertEqual(code, 200)
        self.assertEqual(r.getheader("Content-Type"), "text/event-stream")
        text = data.decode()
        self.assertEqual(text.count("event: line"), len(run["lines"]))
        self.assertIn('event: end\ndata: {"status": "passed"', text)

    # --- connections and the dry-run preview ------------------------------------------------------
    def test_connections_proxmox_ok_and_the_token_never_returned(self):
        px = StandIn()
        try:
            self.set_file(self.config / "dev/tofu.env", f"export PROXMOX_VE_ENDPOINT={px.url}/\n"
                          f"export PROXMOX_VE_API_TOKEN={STANDIN_PVE_TOKEN}\n")
            code, r, data = self.hub.req("GET", "/api/connections?target=dev", raw=True)
            self.assertEqual(code, 200)
            out = json.loads(data)
            checks = {c["name"]: c for c in out["checks"]}
            self.assertEqual(checks["Proxmox API"]["status"], "ok", checks)
            self.assertIn("Proxmox VE 9.1.2", checks["Proxmox API"]["detail"])
            self.assertEqual(checks["OpenBao"]["status"], "skip")
            self.assertTrue(out["read_only"])
            self.assertNotIn(STANDIN_PVE_TOKEN.split("=")[1], data.decode())
            self.assertEqual([(m, p) for m, p, _ in px.calls], [("GET", "/api2/json/version")], "one GET, nothing else")
        finally:
            px.stop()

    def test_connections_token_refused_unreachable_and_missing(self):
        px = StandIn()
        try:
            self.set_file(self.config / "dev/tofu.env", f"PROXMOX_VE_ENDPOINT={px.url}\nPROXMOX_VE_API_TOKEN=ci@pve!starter=wrong\n")
            _, out = self.hub.req("GET", "/api/connections?target=dev")
            c = {x["name"]: x for x in out["checks"]}["Proxmox API"]
            self.assertEqual(c["status"], "fail")
            self.assertIn("refused (401)", c["detail"])
            self.assertNotIn("wrong", json.dumps(out))
        finally:
            px.stop()
        # The stand-in is gone: the same port now refuses the connection.
        _, out = self.hub.req("GET", "/api/connections?target=dev")
        c = {x["name"]: x for x in out["checks"]}["Proxmox API"]
        self.assertEqual(c["status"], "fail")
        self.assertIn("not reachable", c["detail"])
        for text in ("PROXMOX_VE_API_TOKEN=x\n", f"PROXMOX_VE_ENDPOINT=ftp://pve.invalid\nPROXMOX_VE_API_TOKEN={STANDIN_PVE_TOKEN}\n",
                     'PROXMOX_VE_ENDPOINT=https://pve.invalid\nPROXMOX_VE_API_TOKEN=a"b\n'):
            self.set_file(self.config / "dev/tofu.env", text)
            _, out = self.hub.req("GET", "/api/connections?target=dev")
            self.assertEqual({x["name"]: x for x in out["checks"]}["Proxmox API"]["status"], "fail", text)
        self.assertEqual(self.hub.req("GET", "/api/connections?target=staging")[0], 400)

    def test_connections_openbao_health(self):
        bao = StandIn()
        try:
            for health, status, words in ((200, "ok", "active"), (429, "ok", "standby"), (503, "warn", "sealed"),
                                          (501, "warn", "not initialized"), (500, "fail", "HTTP 500")):
                bao.health = health
                self.set_env("dev", f"OPENBAO_ADDR={bao.url}\n")
                _, out = self.hub.req("GET", "/api/connections?target=dev")
                c = {x["name"]: x for x in out["checks"]}["OpenBao"]
                self.assertEqual(c["status"], status, (health, c))
                self.assertIn(words, c["detail"])
            self.assertTrue(all(m == "GET" and p == "/v1/sys/health" and not a for m, p, a in bao.calls), bao.calls)
        finally:
            bao.stop()

    def test_plan_preview_changes_nothing(self):
        argv_file = self.tmp / "work/env/dev/logs/argv"
        before = argv_file.read_text() if argv_file.exists() else None
        code, p = self.hub.req("GET", "/api/plan?target=dev")
        self.assertEqual(code, 200, p)
        self.assertTrue(p["full"] and p["changes_nothing"])
        self.assertEqual(p["command"], "bash hosts/rebuild-k8s.sh <env-dir>")
        self.assertEqual([s["name"] for s in p["stages"]], ["vms", "cluster", "storage", "gitops", "apps", "checks"])
        self.assertEqual(p["never"], ["teardown"])
        self.assertEqual(p["apply_needs"], "typed confirmation 'dev'")
        self.assertTrue(any("--fit" in x for x in p["dry_run_steps"]))
        code, p = self.hub.req("GET", "/api/plan?target=dev&stages=cluster,vms,preflight")
        self.assertEqual(p["command"], "bash hosts/rebuild-k8s.sh <env-dir> --only vms,cluster,preflight")
        self.assertEqual([g["group"] for g in p["groups"]], ["Cluster / nodes", "Preflight"])
        code, p = self.hub.req("GET", "/api/plan?target=prod&stages=vms")
        self.assertEqual(code, 200)
        self.assertFalse(any("--fit" in x for x in p["dry_run_steps"]))
        self.assertIn("--allow-prod-apply", p["apply_needs"])
        for q, want in (("target=prod&stages=preflight", 400), ("target=dev&stages=teardown", 400),
                        ("target=dev&stages=vms;id", 400), ("target=dev&stages=nosuch", 400), ("target=staging", 400)):
            self.assertEqual(self.hub.req("GET", "/api/plan?" + q)[0], want, q)
        after = argv_file.read_text() if argv_file.exists() else None
        self.assertEqual(before, after, "the preview started the script")

    def test_preview_shows_the_last_fit_answer(self):
        self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        _, p = self.hub.req("GET", "/api/plan?target=dev")
        self.assertTrue(p["last_fit"]["fits"])
        self.assertRegex(p["last_fit"]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.set_env("dev", "STUB_FIT=no\n")
        self.run_ok({"target": "dev", "mode": "dry-run", "stages": ["vms"]})
        _, p = self.hub.req("GET", "/api/plan?target=dev")
        self.assertFalse(p["last_fit"]["fits"])
        self.assertIsNone(self.hub.req("GET", "/api/plan?target=prod&stages=vms")[1]["last_fit"])

    # --- the page and the image ---------------------------------------------------------------
    def test_ui_renders_offline(self):
        code, r, data = self.hub.req("GET", "/", raw=True)
        self.assertEqual(code, 200)
        self.assertTrue(r.getheader("Content-Type").startswith("text/html"))
        csp = r.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        html = data.decode()
        self.assertNotIn("{{NONCE}}", html)
        self.assertEqual(html.count(f'nonce="{nonce}"'), 2)
        self.assertIsNone(re.search(r"(?:https?:)?//[A-Za-z0-9-]+\.[A-Za-z]", html), "an outside URL in the page")
        self.assertIsNone(re.search(r"<(?:script|link|img|iframe)[^>]+(?:src|href)=", html, re.I))
        self.assertNotIn("@import", html)
        for words in ("Preflight", "Target &amp; mode", "Deterministic stage pipeline", "Live run console", "Twin rolling hills",
                      "Connections", "Check connections", "Dry-run preview", "changes nothing", "/api/connections", "/api/plan"):
            self.assertIn(words.lower(), html.lower())
        self.assertEqual(self.hub.req("GET", "/healthz")[0], 200)

    def test_redact_unit(self):
        mod = load_server()
        self.assertEqual(mod.redact("2026-12-06T10:00:00Z vms end rc=0 38s"), "2026-12-06T10:00:00Z vms end rc=0 38s")
        self.assertEqual(mod.redact("rebuild: all stages passed"), "rebuild: all stages passed")
        self.assertNotIn("s3cr3t", mod.redact("OPENBAO_SECRET_ID=s3cr3t"))
        self.assertIn("PROXMOX_VE_API_TOKEN: unbound variable", mod.redact("x.sh: line 9: PROXMOX_VE_API_TOKEN: unbound variable"))
        self.assertNotIn("hvs.", mod.redact("vault hvs.CAESIabcdefghijklmnopqrstuvwxyz"))
        self.assertNotIn("AGE-SECRET-KEY-1", mod.redact("AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQ"))
        self.assertNotIn("MIIE", mod.redact("-----BEGIN OPENSSH PRIVATE KEY----- MIIEabc -----END OPENSSH PRIVATE KEY-----"))
        self.assertEqual(mod.redact("x launch-token-value y", ("launch-token-value",)), "x <redacted> y")
        self.assertEqual(mod.redact("-----END RSA PRIVATE KEY-----"), "<redacted private key>")
        self.assertEqual(mod.redact("-----BEGIN PGP PRIVATE KEY BLOCK-----"), "<redacted private key>")

    def test_line_redactor_pem_blocks(self):
        mod = load_server()
        for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "):
            r = mod.LineRedactor()
            out = [r(x) for x in (f"key: -----BEGIN {kind}PRIVATE KEY-----", "Proc-Type: 4,ENCRYPTED", "MIIEbody1",
                                  "MIIEbody2", f"-----END {kind}PRIVATE KEY-----", "next line")]
            self.assertEqual(out, ["key: <redacted private key>", None, None, None, None, "next line"], kind)
            self.assertFalse(r.in_pem_block)
        r = mod.LineRedactor()
        out = [r(x) for x in ("-----BEGIN PGP PRIVATE KEY BLOCK-----", "", "lQOYBGbody", "=abcd",
                              "-----END PGP PRIVATE KEY BLOCK----- then -----BEGIN EC PRIVATE KEY-----", "MHcbody",
                              "-----END EC PRIVATE KEY-----tail")]
        self.assertEqual(out, ["<redacted private key>", None, None, None, " then <redacted private key>", None, "tail"])
        r = mod.LineRedactor(("s3cr3tvalue",))
        self.assertEqual(r("a -----BEGIN OPENSSH PRIVATE KEY----- b3Bl -----END OPENSSH PRIVATE KEY----- s3cr3tvalue"),
                         "a <redacted private key> <redacted>")
        self.assertFalse(r.in_pem_block)
        self.assertIsNone(r.finish())
        r("-----BEGIN OPENSSH PRIVATE KEY-----")
        r("b3BlbnNzaC1rZXktdjEAAAAA")
        self.assertIn("1 lines held back", r.finish())
        self.assertTrue(mod.is_loopback("127.0.0.1") and mod.is_loopback("::1") and mod.is_loopback("localhost"))
        self.assertFalse(mod.is_loopback("0.0.0.0") or mod.is_loopback("192.168.1.10"))

    @needs_central_hub
    def test_containerfile_pins(self):
        cf = (ROOT / "Containerfile").read_text()
        froms = re.findall(r"^FROM\s+(\S+)", cf, re.M)
        self.assertTrue(froms)
        for image in froms:
            self.assertRegex(image, r"^docker\.io/library/python:[0-9.]+-slim-bookworm@sha256:[0-9a-f]{64}$")
        # the same python image the c1 charts pin
        pinned = re.search(r"docker\.io/library/python:\S+", (CENTRAL_HUB / "hosts/kubernetes/home/c1/apps/hub-mcp/values.yaml").read_text()).group(0)
        self.assertIn(pinned, froms)
        self.assertRegex(cf, r"(?m)^USER\s+10001")
        # rebuild-k8s.sh's --fit and every Proxmox call use curl, which the slim base image lacks.
        self.assertRegex(cf, r"apt-get install -y --no-install-recommends [^\n]*\bcurl\b")
        self.assertRegex(cf, r"(?m)^HEALTHCHECK\s")
        self.assertRegex(cf, r"(?m)^ARG TOFU_SHA256_AMD64=8ccbc6f8ee21d2827715f3c6e08a9b3e0209b1e62057c05067ef117e047c1a80$")
        box = (CENTRAL_HUB / "hosts/ansible/roles/agent_box/defaults/main.yml").read_text()
        self.assertIn("agent_box_tofu_version: " + re.search(r"(?m)^ARG TOFU_VERSION=(\S+)$", cf).group(1), box)
        self.assertIn("agent_box_tofu_sha256: 8ccbc6f8ee21d2827715f3c6e08a9b3e0209b1e62057c05067ef117e047c1a80", box)
        self.assertIsNone(re.search(r"(?im)^(?:ENV|ARG)\s+\S*(?:TOKEN|SECRET|PASSWORD|KEY)\S*=", cf.replace("ARG TOFU_SHA256", "")))
        self.assertNotRegex(cf, r"(?m)^(?:COPY|ADD)\s+.*(?:config|\.env|inventor|tfvars|tfstate)")

    def test_containerfile_central_hub_pin(self):
        """D-0067 rule 3: one full central-hub commit per image, fetched and checked, labelled and shown."""
        cf = (ROOT / "Containerfile").read_text()
        self.assertRegex(PINNED, r"^[0-9a-f]{40}$")
        self.assertEqual(re.findall(r"(?m)^ARG CENTRAL_HUB_COMMIT=(\S+)$", cf), [PINNED, PINNED])
        self.assertRegex(cf, r"(?m)^ARG CENTRAL_HUB_REPO=https://github\.com/jonhill90/central-hub\.git$")
        self.assertIn("grep -Eqx '[0-9a-f]{40}'", cf)
        self.assertIn('fetch -q --depth 1 "$CENTRAL_HUB_REPO" "$CENTRAL_HUB_COMMIT"', cf)
        self.assertRegex(cf, r'head=\$\(git -C /src rev-parse HEAD\);[^\n]*\n\s*\[ "\$head" = "\$CENTRAL_HUB_COMMIT" \]')
        self.assertRegex(cf, r'(?m)^LABEL org\.central-hub\.central-hub-commit="\$\{CENTRAL_HUB_COMMIT\}"$')
        self.assertRegex(cf, r'(?m)^\s+STARTER_HUB_CENTRAL_HUB_COMMIT="\$\{CENTRAL_HUB_COMMIT\}"')
        self.assertRegex(cf, r"(?m)^COPY server\.py ui\.html /opt/starter-hub/$")
        ignore = (ROOT / "Containerfile.dockerignore").read_text().split()
        self.assertEqual([x for x in ignore if not x.startswith("#") and x in ("*", "!server.py", "!ui.html")],
                         ["*", "!server.py", "!ui.html"])

    @needs_central_hub
    def test_central_hub_checkout_is_the_pin(self):
        if not (CENTRAL_HUB / ".git").exists():
            self.skipTest("the central-hub tree is not a git checkout")
        head = subprocess.run(["git", "-C", str(CENTRAL_HUB), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, PINNED, "test against the central-hub commit the Containerfile pins")


if __name__ == "__main__":
    unittest.main()
