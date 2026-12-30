# Release and Updates

Operational reference for cutting SemVer releases, fleet self-updates, opt-outs, and manual recovery.

## Cutting a SemVer Release

Run **Actions → Release → Run workflow** (`.github/workflows/release.yml`) on `main`:

- `bump`: `patch`, `minor`, `major`, or `custom` (strict `X.Y.Z` greater than current `VERSION`).
- `dry_run`: runs the full validation, 3-OS CI gate (`.github/workflows/ci.yml`), and archive build without pushing or publishing.

When `dry_run` is false, the workflow:
1. Validates the bump and checks the tag doesn't already exist.
2. Runs the 3-OS CI workflow (`ubuntu-22.04` Python 3.8, `macos-latest` Python 3.12, `windows-latest` Python 3.12).
3. Bumps `VERSION` in `app/metrics.py`, re-runs tests, builds deterministic `tailpulse-vX.Y.Z.tar.gz`, `tailpulse-vX.Y.Z.zip`, and `SHA256SUMS.txt` (excluding `__pycache__`/`.pyc`), atomically pushes `main` + annotated tag `vX.Y.Z`, and creates the GitHub Release with generated notes.

Drafts and prereleases are ignored by all update checks.

## Self-Update & Fleet Behavior

- **Update detection:** Background polling checks GitHub's `releases/latest` with `ETag` (`If-None-Match`) every `TAILPULSE_UPDATE_INTERVAL` seconds (default `21600`, min `300`). Manual `GET /api/update?refresh=1` reuses the `ETag` and is throttled to once per 30 seconds.
- **Verification before swap:** Downloads are pinned to official GitHub release origins/redirects, verified against `SHA256SUMS.txt`, safely extracted (blocking traversal, symlinks, and oversized archives), and checked with `py_compile` + `VERSION` match before swapping `app/` → `app.prev` and restarting the service via a detached helper (`systemd --user`, `launchctl`, or `tailpulse.ps1 restart` on Windows).
- **Fleet updates (`POST /api/update/all`):** Triggers updates on outdated online peers in parallel first, then updates the hub last. Legacy peers (e.g. `v1.0.2` returning `404`/`405`/`501`) report `422 unsupported` with a CLI update prompt and do not block other peers or the hub. While a peer is updating, the hub polls its `/api/update` so failures surface instead of sticking.
- **Installers & CLI (`tailpulse update`):** Fresh installs (`install.sh`, `install.ps1`) and `tailpulse update` default to the latest stable GitHub Release with SHA256 verification on Linux, macOS, and Windows. Use `--check` to check without installing, or `--ref <ref>` / `TAILPULSE_REF=<ref>` / `-Ref <ref>` to target a specific tag, branch, or commit.

## Security & Opt-Outs

- **CSRF:** Mutating endpoints (`POST /api/update`, `/api/update/all`, `/api/devices/<id>/update`) require `X-Tailpulse-Action: update` and same-host `Origin`/`Referer` when present.
- **Git-checkout guard:** Installations inside a `.git` checkout never self-update.
- **`TAILPULSE_WEB_UPDATE=0`:** Disables web-triggered self-updates and remote peer updates (`POST /api/update*` returns `403`).
- **`TAILPULSE_UPDATE_CHECK=0`:** Disables background GitHub release polling.

## Manual Recovery from `app.prev`

If a release compiles and swaps cleanly but crashes at startup, restore the previous version from `app.prev`:

- **Linux / macOS:**
  ```bash
  APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/tailpulse"
  rm -rf "$APP_DIR/app" && mv "$APP_DIR/app.prev" "$APP_DIR/app" && tailpulse restart
  ```
- **Windows (PowerShell):**
  ```powershell
  $d = Join-Path $env:LOCALAPPDATA 'tailpulse'
  tailpulse restart # or stop first, then swap:
  Remove-Item "$d\app" -Recurse -Force; Move-Item "$d\app.prev" "$d\app"; tailpulse restart
  ```
