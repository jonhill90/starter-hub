# Starter-Hub

A local day-0 page that checks, dry-runs and runs central-hub's `hosts/rebuild-k8s.sh`. It adds no rebuild logic of
its own: the stages are read from the script, and an apply runs it with a fixed argument list.

It lived in [central-hub](https://github.com/jonhill90/central-hub) as `hosts/starter-hub/` until central-hub's
D-0067 (`docs/decisions/0067-move-starter-hub-out-of-central-hub-into-its-own-repository.md`) moved it here, with its
history (`git subtree split`). Its rules are central-hub's D-0020 and spec 0014.

| Path | What |
|---|---|
| `server.py` | The web server and API: Python 3 standard library only |
| `ui.html` | The single page it serves |
| `Containerfile` | The image: this repository's server, and central-hub's `hosts/` at one pinned commit |
| `tests/` | The unit tests, the page in headless Chromium, and the image test, with a stand-in Proxmox API |

## Safety rules (D-0020, unchanged by D-0067)

- **Only wraps the script.** No rebuild logic here, no shell, no free-form command; the stages are an allowlist read
  from `rebuild-k8s.sh`. It never passes `--teardown`.
- **dev and dry-run by default.** A dry-run changes nothing. An apply needs a typed confirmation, and a prod apply is
  off unless the server starts with `--allow-prod-apply`; its confirmation names the central-hub commit in use.
- **Loopback only.** It binds `127.0.0.1`. The container binds `0.0.0.0` inside only, with a one-time launch token,
  and the port is published on `127.0.0.1` only.
- **Private files stay outside.** The inventory, tfvars, tokens and state are mounted read-only at run time and never
  copied into the image. The image holds no secret.
- **Output is redacted.** API tokens, `key=value` secrets, JWTs, private keys, the page's own launch and session
  tokens, IP addresses and tailnet names are masked before a line reaches the page.

## Build and run

The image fetches central-hub's `hosts/` at the commit pinned in the `Containerfile` (`ARG CENTRAL_HUB_COMMIT`), so the
build needs network access to GitHub. Build from the committed tree only:

```sh
git archive --format=tar HEAD | docker build -f Containerfile -t starter-hub -
```

Run it with the private config read-only and the work folder in memory, then open the one-time URL from its log:

```sh
docker run --rm --read-only --tmpfs /tmp \
  --tmpfs /run/starter-hub/work:uid=10001,gid=10001,mode=0700 \
  -p 127.0.0.1:8088:8088 \
  -v /path/to/private-config:/run/starter-hub/config:ro \
  starter-hub
docker logs <container>   # starter-hub: open http://127.0.0.1:8088/?token=... (one-time)
```

To run against your own central-hub checkout instead of the baked tree, add a read-only mount over it:

```sh
  -v /path/to/central-hub/hosts:/opt/central-hub/hosts:ro
```

The checkout needs its Ansible collections installed in `hosts/ansible/collections`, as on any controller. The page's
**Image pin** row then says `hosts/` is a mounted checkout, not the pinned commit, and the commit is shown as unknown,
so a prod apply can't be confirmed against it.

Without a container: `python3 server.py --repo /path/to/central-hub --config /path/to/private-config` (loopback, port
8088; see `python3 server.py --help`).

## Bump the pinned central-hub commit

One pinned central-hub commit per image (D-0067 rule 3); bumping it is a pull request here.

1. Set both `ARG CENTRAL_HUB_COMMIT=` lines in `Containerfile` to the new full 40-character commit (the build refuses
   anything else, and refuses a fetched tree that isn't that commit).
2. Run the tests against that commit (below). CI checks out the same commit from the `Containerfile`.
3. Open the pull request. The image's label `org.central-hub.central-hub-commit`, its `STARTER_HUB_CENTRAL_HUB_COMMIT`
   and the page's **Image pin** row all show the new commit.

## Tests

```sh
git clone https://github.com/jonhill90/central-hub.git .central-hub   # git-ignored; or set CENTRAL_HUB_ROOT
git -C .central-hub checkout "$(sed -n 's/^ARG CENTRAL_HUB_COMMIT=//p' Containerfile | head -1)"

python3 -I -m unittest discover -s tests -p test_starter_hub.py -v   # cases that need .central-hub skip without it
python3 -I tests/test_starter_hub_connect_ui.py                       # needs Playwright and its Chromium
bash tests/test_starter_hub_image.sh                                  # needs Docker with buildx, and sudo
```

CI (`.github/workflows/ci.yml`) runs all three on every pull request and push to `main`; the image is built for
linux/amd64 and never pushed.
