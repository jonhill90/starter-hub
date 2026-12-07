#!/usr/bin/env python3
# Moved here from jonhill90/central-hub's .github/hosts-check/tests/ by plain copy (central-hub D-0067 rule 4), adapted
# to this repository's layout: server.py at its root, the stand-in in tests/, and the real hosts/rebuild-k8s.sh from a
# central-hub checkout at the pinned commit (CENTRAL_HUB_ROOT, default .central-hub/).
"""Starter-Hub's Connections card in a real browser (docs/specs/0019-openbao-route-and-starter-hub-ui-ci-tests.md).

test_starter_hub.py calls server.py's API; this one drives the page itself, as the owner would, in headless Chromium
(Playwright for Python, the version role agent_box pins in files/playwright-requirements.txt):
  1. The real server.py runs on loopback with a launch token, central-hub's real hosts/rebuild-k8s.sh, and a
     private config with dev and prod. dev's Proxmox API is the stand-in tests/pve_standin.py and its secrets store
     a stand-in OpenBao health endpoint, both on loopback; prod's Proxmox address answers nothing and it sets no store.
  2. The launch URL signs the browser in; the page loads with its stage list and its dry-run preview filled from the
     live API, and the Connections card says it has not checked yet.
  3. Clicking "Check connections" runs the page's own handler: while the server's answer is held back the button is
     disabled and the card says checking; once it arrives, two badges: Proxmox API ok (the stand-in's version, with
     the rebuild's token) and OpenBao ok (sys/health 200). The stand-ins saw one GET each, the page did not reload,
     and the token's value is nowhere in the page.
  4. Switching the target to prod clears the card and the preview follows; checking again shows Proxmox API failed
     (not reachable) and OpenBao skipped (no OPENBAO_ADDR).
  5. The page made no request outside the server, logged no error, and a browser without the session is refused.
Needs: python3 with playwright and its Chromium (`playwright install chromium`), curl, bash, git, and a central-hub
checkout. Loopback only.
Usage: [CENTRAL_HUB_ROOT=<central-hub checkout>] python3 -I tests/test_starter_hub_connect_ui.py
"""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server.py"
STANDIN = ROOT / "tests/pve_standin.py"
CENTRAL_HUB = Path(os.environ.get("CENTRAL_HUB_ROOT") or ROOT / ".central-hub").resolve()
TOKEN_ID = "ci@pve!connect"
TOKEN = TOKEN_ID + "=00000000-0000-0000-0000-000000000000"
failed = 0


def ok(what):
    print(f"ok   {what}", flush=True)


def check(cond, what, detail=None):
    global failed
    if cond:
        ok(what)
    else:
        failed += 1
        print(f"FAIL {what}{'' if detail is None else ': ' + repr(detail)}", flush=True)


def free_ports(n):
    """n different free loopback ports: every socket stays open until all are chosen, so no two picks are the same."""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def wait_http(url, what, proc=None, log=None):
    for _ in range(80):
        try:
            with urlopen(url, timeout=1):
                return
        except OSError as e:
            if getattr(e, "code", None):  # an HTTP error is an answer
                return
        if proc is not None and proc.poll() is not None:
            break
        time.sleep(0.25)
    tail = "".join(open(log).readlines()[-10:]) if log else ""
    sys.exit(f"FAIL {what} did not start{chr(10) + tail if tail else ''}")


class BaoHealth(BaseHTTPRequestHandler):
    """A stand-in OpenBao: GET /v1/sys/health answers 200 (initialized, unsealed, active); every request is kept."""
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        BaoHealth.seen.append((self.command, self.path))
        code = 200 if self.path == "/v1/sys/health" else 404
        body = json.dumps({"initialized": True, "sealed": False, "standby": False} if code == 200 else {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_PUT = do_DELETE = do_GET


def write_config(cfg, pve_port, bao_port, dead_port):
    for env, endpoint, extra in (("dev", f"http://127.0.0.1:{pve_port}/", f"OPENBAO_ADDR=http://127.0.0.1:{bao_port}\n"),
                                 ("prod", f"http://127.0.0.1:{dead_port}/", "")):
        d = cfg / env
        d.mkdir(parents=True, mode=0o700)
        (d / "tofu.env").write_text(f"export PROXMOX_VE_ENDPOINT={endpoint}\nexport PROXMOX_VE_API_TOKEN={TOKEN}\n")
        (d / "k8s.tfvars").write_text('proxmox_node_name = "examplehv01"\n')
        (d / "inventory.yml").write_text("")
        (d / "rebuild.env").write_text(
            f"ENV_NAME={env}\nVM_ID_MIN=250\nVM_ID_MAX=257\nTFVARS={d}/k8s.tfvars\nTFSTATE={d}/none.tfstate\n"
            f"TOFU_ENV={d}/tofu.env\nINVENTORY={d}/inventory.yml\n{extra}")
        for f in d.iterdir():
            f.chmod(0o600)


def badge(page, name):
    """The class of the check's dot and its line's text, once the check's line is there."""
    li = page.locator(f'#cnChecks li[data-check="{name}"]')
    expect(li).to_have_count(1, timeout=20000)
    return li.locator(".dot").get_attribute("class"), li.inner_text()


def main():
    if not (CENTRAL_HUB / "hosts/rebuild-k8s.sh").is_file():
        sys.exit(f"FAIL no central-hub checkout at {CENTRAL_HUB}: set CENTRAL_HUB_ROOT")
    tmp = Path(tempfile.mkdtemp(prefix="sh-connect-ui-"))
    procs = []
    try:
        bao = ThreadingHTTPServer(("127.0.0.1", 0), BaoHealth)  # bound first, so the picks below can't take its port
        pve_port, hub_port, dead_port = free_ports(3)
        threading.Thread(target=bao.serve_forever, daemon=True).start()
        write_config(tmp / "config", pve_port, bao.server_port, dead_port)
        (tmp / "work").mkdir(mode=0o700)

        # 1
        pve_log = open(tmp / "pve.log", "a")  # append: the file is emptied below while open
        procs.append(subprocess.Popen([sys.executable, "-I", str(STANDIN)], stdout=pve_log, stderr=subprocess.STDOUT,
                                      env={"PATH": os.environ["PATH"], "BIND": "127.0.0.1", "PORT": str(pve_port),
                                           "TOKEN_ID": TOKEN_ID}))
        wait_http(f"http://127.0.0.1:{pve_port}/api2/json/version", "the stand-in Proxmox API", procs[-1], tmp / "pve.log")
        launch = secrets.token_urlsafe(24)
        hub_log = open(tmp / "hub.log", "w")
        procs.append(subprocess.Popen(
            [sys.executable, "-I", str(SERVER), "--host", "127.0.0.1", "--port", str(hub_port), "--token", launch,
             "--config", str(tmp / "config"), "--work", str(tmp / "work"), "--repo", str(CENTRAL_HUB)],
            stdout=hub_log, stderr=subprocess.STDOUT, env={"PATH": os.environ["PATH"], "HOME": str(tmp)}))
        base = f"http://127.0.0.1:{hub_port}"
        wait_http(base + "/healthz", "Starter-Hub", procs[-1], tmp / "hub.log")
        ok("server.py, the stand-in Proxmox API and the stand-in OpenBao run on loopback")
        open(tmp / "pve.log", "w").close()  # the readiness probe's line is not the page's

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context()
            page = ctx.new_page()
            requests, errors = [], []
            page.on("request", lambda r: requests.append(r.url))
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: m.type == "error" and errors.append(m.text))

            # 2
            resp = page.goto(f"{base}/?token={launch}")
            check(resp is not None and resp.ok and page.url == base + "/", "the launch URL signs the browser in and lands on /",
                  page.url)
            expect(page).to_have_title("Starter-Hub · Day-0")
            expect(page.locator("#pipe li.stage").first).to_be_visible(timeout=20000)
            check(page.locator("#pipe li.stage").count() >= 3, "the stage list is filled from the real rebuild-k8s.sh")
            expect(page.locator("#pvCmd")).to_contain_text("rebuild-k8s.sh", timeout=20000)
            expect(page.locator("#pvStages .chip").first).to_be_visible()
            ok(f"the dry-run preview is rendered: {page.locator('#pvCmd').inner_text()!r}")
            expect(page.locator("#cnChecks")).to_contain_text("Not checked yet")
            expect(page.locator("#pfPin")).to_contain_text("not an image build", timeout=20000)
            ok("the image pin row says this is not an image build (no STARTER_HUB_CENTRAL_HUB_COMMIT)")
            ok("the Connections card has not checked yet")

            # 3: hold the server's answer back to see the handler's in-between state, then let it through.
            held = []
            page.route("**/api/connections?*", lambda route: held.append(route))
            button = page.get_by_role("button", name="Check connections")
            button.click()
            expect(button).to_be_disabled()
            expect(page.locator("#cnChecks")).to_have_text("checking…")
            ok("clicked Check connections: the button is disabled and the card says checking while the server answers")
            for _ in range(80):
                if held:
                    break
                page.wait_for_timeout(50)
            check(len(held) == 1 and "target=dev" in held[0].request.url, "the click asked the live API for dev's connections",
                  [r.request.url for r in held])
            held[0].continue_()
            page.unroute("**/api/connections?*")
            cls, text = badge(page, "Proxmox API")
            check(cls == "dot ok" and "dev: Proxmox API" in text and "Proxmox VE 9.1.2" in text,
                  "badge Proxmox API: ok, the stand-in's version read with the rebuild's token", (cls, text))
            cls, text = badge(page, "OpenBao")
            check(cls == "dot ok" and "sys/health 200" in text, "badge OpenBao: ok, sys/health 200", (cls, text))
            expect(button).to_be_enabled()
            check(page.locator("#cnChecks li").count() == 2, "exactly two badges")
            ok_color = page.locator('#cnChecks li[data-check="Proxmox API"] .dot').evaluate(
                "e => getComputedStyle(e).backgroundColor")
            check(ok_color not in ("", "rgba(0, 0, 0, 0)", "transparent"), "the ok badge is drawn in a colour", ok_color)
            seen = [json.loads(x) for x in open(tmp / "pve.log") if x.startswith('{"method"')]
            check(seen == [{"method": "GET", "path": "/api2/json/version", "auth": True}],
                  "the stand-in Proxmox API saw one GET of its version, with the rebuild's token", seen)
            check(BaoHealth.seen == [("GET", "/v1/sys/health")], "the stand-in OpenBao saw one GET of sys/health",
                  BaoHealth.seen)
            html = page.content()
            check("00000000-0000-0000-0000-000000000000" not in html and launch not in html,
                  "neither the Proxmox token's value nor the launch token is in the page")
            check(page.evaluate("performance.getEntriesByType('navigation').length") == 1 and page.url == base + "/",
                  "the page did not reload")

            # 4
            page.locator('#segTarget button[data-v="prod"]').click()
            expect(page.locator("#cnChecks")).to_have_text("Not checked yet for prod.")
            expect(page.locator("#fitPill")).to_contain_text("fit: dev only", timeout=20000)
            ok("target prod: the card is cleared and the preview follows")
            button.click()
            cls, text = badge(page, "Proxmox API")
            check(cls == "dot bad" and "prod: Proxmox API" in text and "not reachable" in text,
                  "badge Proxmox API on prod: failed, not reachable", (cls, text))
            cls, text = badge(page, "OpenBao")
            check(cls == "dot skip" and "OPENBAO_ADDR is not set" in text, "badge OpenBao on prod: skipped", (cls, text))

            # 5
            outside = [u for u in requests if not u.startswith(base + "/")]
            check(not outside, "the page asked nothing outside the server", outside)
            check(not errors, "the page logged no error", errors)
            other = browser.new_context().new_page()
            r = other.goto(base + "/")
            check(r is not None and r.status == 401, "a browser without the session is refused the page",
                  r.status if r else None)
            check(other.request.get(base + "/api/connections?target=dev").status == 401,
                  "and refused the connection check")
            browser.close()
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        subprocess.run(["rm", "-rf", str(tmp)], check=False)
    if failed:
        sys.exit(f"starter-hub connect ui: {failed} failed")
    print("starter-hub connect ui: PASS")


if __name__ == "__main__":
    main()
