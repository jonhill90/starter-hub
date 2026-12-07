#!/usr/bin/env python3
# Moved here from jonhill90/central-hub's .github/hosts-check/starter-hub/ by plain copy (central-hub D-0067 rule 4).
"""A stand-in Proxmox VE API for CI's Starter-Hub tests (tests/test_starter_hub_image.sh and
tests/test_starter_hub_connect_ui.py; central-hub's docs/specs/0016-vps-ci-rehearsals-and-starter-hub-checks.md). Plain HTTP on 8006, made-up figures, no lab.

It answers the reads hosts/rebuild-k8s.sh's memory preflight makes, and the connection check's version read:
  GET /api2/json/version                      {"version": "9.1.2"}
  GET /api2/json/cluster/resources?type=vm    the guests in GUESTS (JSON list, default none)
  GET /api2/json/nodes/<node>/status          memory with FREE_MIB available of 32 GiB
  GET /api2/json/nodes/<node>/storage         one lvmthin storage
Every request, of any method, is printed as one JSON line {"method", "path", "auth"} to stdout, where auth only says
whether the PVEAPIToken header carried TOKEN_ID (never its value). Anything but those GETs answers 405, so a write
(a VM shutdown or start) is both refused and on the record.
Usage: FREE_MIB=16000 GUESTS='[...]' TOKEN_ID='ci@pve!fit' [BIND=0.0.0.0] [PORT=8006] pve_standin.py
"""
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MIB = 1048576
FREE = int(os.environ.get("FREE_MIB", "16000"))
GUESTS = json.loads(os.environ.get("GUESTS", "[]"))
TOKEN_ID = os.environ.get("TOKEN_ID", "")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, data):
        body = json.dumps({"data": data}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        auth = self.headers.get("Authorization", "")
        print(json.dumps({"method": self.command, "path": self.path,
                          "auth": bool(TOKEN_ID) and auth.startswith(f"PVEAPIToken={TOKEN_ID}=")}), flush=True)
        if self.command != "GET":
            return self.reply(405, None)
        if self.path == "/api2/json/version":
            return self.reply(200, {"version": "9.1.2", "release": "9.1"})
        if self.path == "/api2/json/cluster/resources?type=vm":
            return self.reply(200, GUESTS)
        if re.fullmatch(r"/api2/json/nodes/[a-z0-9-]+/status", self.path):
            total = 32768 * MIB
            return self.reply(200, {"memory": {"total": total, "used": total - FREE * MIB, "available": FREE * MIB},
                                    "ksm": {"shared": 0}, "swap": {"total": 0, "used": 0}})
        if re.fullmatch(r"/api2/json/nodes/[a-z0-9-]+/storage", self.path):
            return self.reply(200, [{"storage": "local-lvm", "type": "lvmthin"}])
        return self.reply(404, None)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


if __name__ == "__main__":
    bind, port = os.environ.get("BIND", "0.0.0.0"), int(os.environ.get("PORT", "8006"))
    print(json.dumps({"listening": port}), flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()
    sys.exit(0)
