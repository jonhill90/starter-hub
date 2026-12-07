#!/usr/bin/env bash
# Moved here from jonhill90/central-hub's .github/hosts-check/tests/ by plain copy (central-hub D-0067 rule 4), adapted
# to this repository's layout: the Containerfile at its root, which fetches central-hub's hosts/ at its pinned commit.
# The Starter-Hub image, built and run (central-hub's docs/specs/0016-vps-ci-rehearsals-and-starter-hub-checks.md; the
# image is spec 0014's). test_starter_hub.py tests server.py against a stub script; this one tests the image against
# the real hosts/rebuild-k8s.sh it carries, with a stand-in Proxmox API (tests/pve_standin.py) on a private network:
#   1. Build: Containerfile from this repository's committed tree (git archive, as its header says), for linux/amd64,
#      with no cache and no push, loaded into the local Docker only. The build fetches the pinned central-hub commit.
#   2. The image: runs as uid 10001, carries bash, curl, ssh, tofu 1.13.1 and ansible-playbook; its label,
#      STARTER_HUB_CENTRAL_HUB_COMMIT and baked commit name the Containerfile's pinned central-hub commit; it has no
#      central-hub copy of Starter-Hub; and its rebuild-k8s.sh passes bash -n. A short or unknown pin fails the build.
#   3. The entrypoint, as its header runs it (read-only root, tmpfs work folder, private config mounted read-only, the
#      one-time launch URL in its log): /healthz, sign-in, preflight ready for dev, and the connection check reaching
#      the stand-in with the rebuild's own token.
#   4. Dry-runs through the page's own API, which run the real `rebuild-k8s.sh <env-dir> --fit`: "fit: yes" with room;
#      "fit: yes" when VM 300 (the CI runner) running would be stopped by a real run and is counted as freed; and
#      "fit: no" when short, reported as a note while the dry-run still passes; each preview shows that answer.
#   5. Read-only: the stand-in saw GET requests only, every one carrying the rebuild's token, on the paths the memory
#      preflight and the connection check read. No shutdown, no start, no write of any kind.
# Usage: bash tests/test_starter_hub_image.sh   (needs git, docker with buildx, curl, python3, network to GitHub; sudo
# to hand the config to the image's uid 10001, as the owner's files are theirs)
set -uo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
here=$root/tests
t=$(mktemp -d)
image=localhost/starter-hub-ci:$$
net=starter-hub-ci-$$
hub=starter-hub-ci-$$ pve=pve-standin
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
cleanup() {
  docker rm -f "$hub" "$pve-$$" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  docker rmi -f "$image" >/dev/null 2>&1 || true
  sudo rm -rf "$t" 2>/dev/null || rm -rf "$t"
}
trap cleanup EXIT

# 1
sha=$(sed -n 's/^ARG CENTRAL_HUB_COMMIT=\([0-9a-f]\{40\}\)$/\1/p' "$root/Containerfile" | sort -u)
[ "$(printf '%s\n' "$sha" | wc -l | tr -d ' ')" = 1 ] && [ -n "$sha" ] \
  && ok "the Containerfile pins one full central-hub commit: $sha" || { bad "pinned commit: '$sha'"; exit 1; }
# STARTER_HUB_REV: the commit of this repository to build (default HEAD), e.g. "$(git stash create)" before committing.
rev=${STARTER_HUB_REV:-HEAD}
build() { git -C "$root" archive --format=tar "$rev" | docker buildx build --platform linux/amd64 --load -f Containerfile "$@" -; }
if build --no-cache -t "$image" > "$t/build.log" 2>&1; then
  ok "the image builds for linux/amd64 from the committed tree, no cache, loaded locally, not pushed"
else bad "the image does not build: $(tail -30 "$t/build.log")"; exit 1; fi
for pin in "${sha:0:12}" 0000000000000000000000000000000000000000; do
  if build --build-arg CENTRAL_HUB_COMMIT="$pin" --target central-hub -t "$image-bad" > "$t/bad.log" 2>&1; then
    bad "a build with CENTRAL_HUB_COMMIT=$pin succeeded"; docker rmi -f "$image-bad" >/dev/null 2>&1
  else ok "a build with CENTRAL_HUB_COMMIT=${pin:0:12}… is refused"; fi
done
[ "$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$image")" = linux/amd64 ] && ok "the image is linux/amd64" \
  || bad "the image is $(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$image")"

# 2
# HOME on the tmpfs: the image user's home is in the work folder, which only the entrypoint's run line mounts, and
# server.py gives every tool it runs a writable HOME too (ansible-playbook exits 5 when it cannot make ~/.ansible/tmp).
in_image() { docker run --rm --read-only --tmpfs /tmp -e HOME=/tmp "$image" "$@"; }
[ "$(in_image id -u)" = 10001 ] && ok "the image runs as uid 10001" || bad "uid $(in_image id -u)"
in_image tofu version | grep -q '^OpenTofu v1.13.1$' && ok "tofu is 1.13.1" || bad "tofu: $(in_image tofu version | head -1)"
for tool in "bash --version" "curl --version" "ssh -V" "ansible-playbook --version" "git --version"; do
  # shellcheck disable=SC2086
  in_image $tool > "$t/tool.log" 2>&1 && ok "the image has ${tool%% *}" || bad "the image lacks ${tool%% *}: $(tail -3 "$t/tool.log")"
done
[ "$(docker image inspect -f '{{index .Config.Labels "org.central-hub.central-hub-commit"}}' "$image")" = "$sha" ] \
  && ok "the image's label names the pinned central-hub commit" || bad "label org.central-hub.central-hub-commit"
# shellcheck disable=SC2016
[ "$(in_image sh -c 'printf %s "$STARTER_HUB_CENTRAL_HUB_COMMIT"')" = "$sha" ] \
  && ok "STARTER_HUB_CENTRAL_HUB_COMMIT is the pinned commit" || bad "STARTER_HUB_CENTRAL_HUB_COMMIT"
[ "$(in_image cat /opt/central-hub/hosts/.starter-hub-commit)" = "$sha" ] && ok "the image carries the commit it was built from" || bad "commit file"
in_image test ! -e /opt/central-hub/hosts/starter-hub -a ! -e /opt/central-hub/.git -a -f /opt/starter-hub/server.py \
  && ok "the image runs this repository's server.py, with no central-hub copy of it and no .git" || bad "image layout"
in_image bash -n hosts/rebuild-k8s.sh && ok "the image's rebuild-k8s.sh passes bash -n" || bad "bash -n failed in the image"

# 3: the private config, as the owner keeps it (owned by the image's user, files 0600, folders 0700).
cfg=$t/config/dev
mkdir -p "$cfg"
cat > "$cfg/k8s.tfvars" <<'X'
proxmox_node_name = "examplehv01"
node_vnet         = "dev"
nodes = {
  cp1 = { vm_id = 250, role = "control-plane" }
  w1  = { vm_id = 251, role = "worker" }
}
X
# The token has Proxmox's shape and a made-up value; the stand-in checks only its ID.
scheme=http
printf 'export PROXMOX_VE_ENDPOINT=%s\nexport PROXMOX_VE_API_TOKEN=%s\n' "$scheme://$pve:8006/" \
  'ci@pve!fit=00000000-0000-0000-0000-000000000000' > "$cfg/tofu.env"
: > "$cfg/inventory.yml"
c=/run/starter-hub/config/dev
printf 'ENV_NAME=dev\nVM_ID_MIN=250\nVM_ID_MAX=257\nTFVARS=%s/k8s.tfvars\nTFSTATE=%s/none.tfstate\nTOFU_ENV=%s/tofu.env\nINVENTORY=%s/inventory.yml\nPREFLIGHT_SHORT_NODE=keep-dev\n' \
  "$c" "$c" "$c" "$c" > "$cfg/rebuild.env"
chmod 0600 "$cfg"/*; chmod 0700 "$cfg" "$t/config"
sudo chown -R 10001:10001 "$t/config"

docker network create --internal "$net" >/dev/null
standin() { # <free MiB> <guests JSON>: (re)start the stand-in API on the network
  docker rm -f "$pve-$$" >/dev/null 2>&1 || true
  docker run -d --name "$pve-$$" --network "$net" --network-alias "$pve" --read-only \
    -e FREE_MIB="$1" -e GUESTS="$2" -e TOKEN_ID='ci@pve!fit' \
    -v "$here/starter-hub/pve_standin.py:/standin/pve_standin.py:ro" "$image" python3 -I /standin/pve_standin.py >/dev/null
  for _ in $(seq 1 20); do docker logs "$pve-$$" 2>/dev/null | grep -q listening && return 0; sleep 0.5; done
  return 1
}
standin 16000 '[]' || { bad "the stand-in API did not start"; exit 1; }
# The run line from the Containerfile's header, published on loopback only; then joined to the stand-in's internal
# network, which has no way out, so the API it reaches is the stand-in's.
docker run -d --name "$hub" --read-only --tmpfs /tmp \
  --tmpfs /run/starter-hub/work:uid=10001,gid=10001,mode=0700 -p 127.0.0.1::8088 \
  -v "$t/config:/run/starter-hub/config:ro" "$image" >/dev/null
docker network connect "$net" "$hub"
url=""
for _ in $(seq 1 30); do
  url=$(docker logs "$hub" 2>&1 | sed -n 's|^starter-hub: open http://127.0.0.1:8088/?token=\([A-Za-z0-9_-]*\) (one-time)$|\1|p')
  [ -n "$url" ] && break; sleep 1
done
port=$(docker port "$hub" 8088/tcp | sed -n 's/^127\.0\.0\.1:\([0-9]*\)$/\1/p' | head -1)
base=http://127.0.0.1:$port
[ -n "$url" ] && [ -n "$port" ] && ok "the entrypoint starts and prints its one-time launch URL" || { bad "no launch URL: $(docker logs "$hub" 2>&1 | tail -5)"; exit 1; }
curl -fsS "$base/healthz" | grep -qx ok && ok "/healthz answers" || bad "/healthz"
code=$(curl -s -o /dev/null -w '%{http_code}' -c "$t/jar" "$base/?token=$url")
[ "$code" = 303 ] && ok "the launch token signs in once (303 and a session cookie)" || bad "sign-in: $code"
api() { curl -sS -b "$t/jar" -H 'Content-Type: application/json' "$@"; }
pf=$(api "$base/api/preflight?target=dev")
python3 -I -c 'import json,sys; p=json.loads(sys.argv[1]); assert p["target"]["ready"], p["target"]["checks"]; assert p["config"]["readonly"]; assert all(t["found"] for t in p["tools"] if t["required"])' "$pf" \
  && ok "preflight: the config is read-only, every required tool is found, dev is ready" || bad "preflight: $pf"
python3 -I -c 'import json,sys; p=json.loads(sys.argv[1]); assert p["central_hub_commit"] == {"sha": sys.argv[2], "short": sys.argv[2][:7], "tree": "pinned"}, p["central_hub_commit"]; assert p["commit"]["sha"] == sys.argv[2], p["commit"]' "$pf" "$sha" \
  && ok "preflight names the pinned central-hub commit, and hosts/ is that commit's tree" || bad "preflight central_hub_commit: $pf"
cn=$(api "$base/api/connections?target=dev")
python3 -I -c 'import json,sys; c={x["name"]: x for x in json.loads(sys.argv[1])["checks"]}; assert c["Proxmox API"]["status"] == "ok" and "9.1.2" in c["Proxmox API"]["detail"], c' "$cn" \
  && ok "the connection check reaches the Proxmox API with the rebuild's token" || bad "connections: $cn"

# 4
dry() { # <expect fits yes|no> <words> <label>: one dry-run of stage vms through the API, waited for
  local run id st
  run=$(api -X POST -d '{"target": "dev", "mode": "dry-run", "stages": ["vms"]}' "$base/api/runs")
  id=$(python3 -I -c 'import json,sys; print(json.loads(sys.argv[1])["id"])' "$run" 2>/dev/null) || { bad "$3: no run: $run"; return; }
  for _ in $(seq 1 120); do
    st=$(api "$base/api/runs/$id")
    python3 -I -c 'import json,sys; sys.exit(json.loads(sys.argv[1])["status"] == "running")' "$st" && break
    sleep 0.5
  done
  if python3 -I - "$st" "$1" "$2" <<'P'
import json, sys
run, fits, words = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
text = "\n".join(x["text"] for x in run["lines"])
assert run["status"] == "passed", (run["status"], text)
assert "fit check (read-only): hosts/rebuild-k8s.sh <env-dir> --fit" in text, text
assert "preflight: the declared dev VMs need 12288 MiB" in text, text
assert words in text, (words, text)
assert ("\nfit: yes" in text) if fits == "yes" else ("fit: no. A full dev run's memory preflight would refuse now" in text), text
assert "plan: apply would run: bash hosts/rebuild-k8s.sh <env-dir> --only vms" in text, text
assert "00000000-0000" not in text, "the token's value in the output"
P
  then ok "$3"; else bad "$3: $(python3 -I -c 'import json,sys; print([x["text"] for x in json.loads(sys.argv[1])["lines"]][-12:])' "$st")"; fi
  pv=$(api "$base/api/plan?target=dev&stages=vms")
  python3 -I -c 'import json,sys; f=json.loads(sys.argv[1])["last_fit"]; assert f and f["fits"] == (sys.argv[2] == "yes"), f' "$pv" "$1" \
    && ok "  the preview shows that fit answer" || bad "  preview last_fit: $pv"
}
dry yes "node free memory 16000 MiB" "dry-run with room: the real --fit says fit: yes"
docker logs "$pve-$$" > "$t/standin-1.log" 2>&1
standin 11000 '[{"vmid": 300, "type": "qemu", "status": "running", "maxmem": 2147483648, "mem": 1073741824, "name": "ci-runner"}]'
dry yes "VM 300 is running; a run would stop it; its maxmem 2048 MiB counted as freed, estimate 13048 MiB" \
  "dry-run short but for VM 300: fit: yes, counting VM 300 as freed and stopping nothing"
docker logs "$pve-$$" > "$t/standin-2.log" 2>&1
standin 8000 '[]'
dry no "preflight: refused, free memory 8000 MiB is below 12800 MiB" "dry-run short: fit: no, a note, the dry-run still passes"
docker logs "$pve-$$" > "$t/standin-3.log" 2>&1

# 5
if python3 -I - "$t"/standin-[123].log <<'P'
import json, re, sys
reqs = [json.loads(x) for p in sys.argv[1:] for x in open(p) if x.startswith('{"method"')]
allowed = re.compile(r"^/api2/json/(version|cluster/resources\?type=vm|nodes/examplehv01/(status|storage))$")
assert reqs, "no request reached the stand-in"
assert all(r["method"] == "GET" for r in reqs), [r for r in reqs if r["method"] != "GET"]
assert all(allowed.match(r["path"]) for r in reqs), [r["path"] for r in reqs if not allowed.match(r["path"])]
assert all(r["auth"] for r in reqs), "a request without the rebuild's token"
print(f"{len(reqs)} requests, all GET")
P
then ok "read-only: the stand-in saw GET requests only, each with the rebuild's token, on the preflight's and the check's paths"
else bad "the stand-in saw a request that was not a read"; cat "$t"/standin-[123].log; fi
exit $fail
