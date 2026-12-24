# starter-hub: agent orientation

*(`CLAUDE.md` is a symlink to this file; edit `AGENTS.md` only.)*

**What this is:** local day-0 bootstrap container and loopback UI wrapping `jonhill90/central-hub`'s `hosts/rebuild-k8s.sh` (`central-hub D-0020`, `D-0067`, `spec 0014`). Follows `central-hub STD-0009` (`app` archetype).

## Hard Rules

1. **Owner's typed go before prod changes (approval rule).** A prod apply or destructive infrastructure action requires the owner's explicit typed go naming the exact action and commit; `server.py` keeps prod applies disabled unless `--allow-prod-apply` is explicitly passed and confirmed.
2. **Wrap only — never duplicate rebuild logic.** `server.py` reads stages as an allowlist from `rebuild-k8s.sh` and invokes it with fixed arguments. Never add shell execution, free-form commands, or `--teardown`.
3. **Loopback and dry-run by default.** Keep `server.py` bound to `127.0.0.1` (container port published on `127.0.0.1` only with a one-time launch token).
4. **Zero private values or secrets in git (`central-hub D-0013`).** Inventories, tfvars, tokens, and state are mounted read-only at run time and never copied into the image. Preserve output redaction in `server.py`.
5. **Stdlib-only server.** `server.py` uses Python 3 standard library only; do not add runtime dependencies without a recorded decision.
6. **Pin `CENTRAL_HUB_COMMIT` by full 40-char SHA.** Update both `ARG CENTRAL_HUB_COMMIT` lines in `Containerfile` deliberately and verify CI passes against that exact commit.
7. **Branch + PR discipline.** Work on a short-lived branch, keep commits SSH-signed with zero `Co-authored-by` trailers, and verify CI is green before squash-merging.

## Where to Look

| Need | Location |
|---|---|
| Human overview, safety model, build and run | [README.md](README.md) |
| Loopback HTTP server and redaction logic | `server.py` |
| Single-page day-0 UI | `ui.html` |
| Container image definition and `central-hub` pin | `Containerfile` |
| Unit, headless Chromium UI, and container image tests | `tests/` |
| CI workflow (`unit`, `ui`, `image`) | `.github/workflows/ci.yml` |
| Vulnerability reporting | [SECURITY.md](SECURITY.md) |

## Validation

```bash
python3 -I -m unittest discover -s tests -p test_starter_hub.py -v
bash tests/test_starter_hub_image.sh
```
