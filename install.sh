#!/usr/bin/env bash
# tailpulse installer: https://github.com/SandunRathsara/tailpulse
#
#   curl -fsSL https://raw.githubusercontent.com/SandunRathsara/tailpulse/main/install.sh | bash
#
# Installs into your home directory and runs as a user service on Linux or macOS.
# Re-run it any time to update. Environment overrides:
#   TAILPULSE_PORT=61210        local port (127.0.0.1 only)
#   TAILPULSE_HTTPS_PORT=8456   tailnet HTTPS port
#   TAILPULSE_REF=v1.2.3        release tag, branch, or commit to install
#                               (default: latest stable release; use main for bleeding edge)
set -euo pipefail

REPO="${TAILPULSE_REPO:-SandunRathsara/tailpulse}"
REF=""
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/tailpulse"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/tailpulse"
CONF="$CONF_DIR/env"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
BIN_DIR="$HOME/.local/bin"
OS="$(uname -s)"
PLIST="$HOME/Library/LaunchAgents/io.tailpulse.agent.plist"

if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' N=$'\e[0m'; else B="" G="" Y="" R="" N=""; fi
step() { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s!%s %s\n' "$Y" "$N" "$*" >&2; }
die()  { printf '%s✗%s %s\n' "$R" "$N" "$*" >&2; exit 1; }

mode=hub
while [[ $# -gt 0 ]]; do
  case "$1" in
    --hub) mode=hub ;;
    --peer) mode=peer ;;
    -h|--help) echo "Usage: install.sh [--hub | --peer]"; exit 0 ;;
    *) die "Unknown option: $1. See install.sh --help." ;;
  esac
  shift
done

[[ "$OS" == Linux || "$OS" == Darwin ]] || die "tailpulse supports Linux and macOS."
[[ $EUID -ne 0 ]] || die "Run this as your normal user, not root. It installs into your home directory."
if [[ "$OS" == Linux ]]; then
  command -v systemctl >/dev/null || die "systemd is required."
  systemctl --user show-environment >/dev/null 2>&1 || die "Can't reach your systemd user session. Log in directly (or over SSH) as $USER and try again."
else
  command -v launchctl >/dev/null || die "launchctl is required."
  DOMAIN="gui/$(id -u)"
fi
command -v python3 >/dev/null || die "python3 is required. Install it with your package manager."
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required."

http_get() {
  if command -v curl >/dev/null; then curl -fsSL "$1"
  elif command -v wget >/dev/null; then wget -qO- "$1"
  else return 1; fi
}

latest_release() {
  python3 - "$REPO" <<'PY'
import json
import re
import sys
import urllib.error
import urllib.request

repo = sys.argv[1]
req = urllib.request.Request(
    f"https://api.github.com/repos/{repo}/releases/latest",
    headers={"Accept": "application/vnd.github+json", "User-Agent": "tailpulse-installer"},
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
except urllib.error.HTTPError as exc:
    sys.exit(2 if exc.code == 404 else 1)
except OSError:
    sys.exit(1)

if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
    sys.exit(2)
tag = data.get("tag_name") or ""
if not re.match(r"^v[0-9]+\.[0-9]+\.[0-9]+$", tag):
    sys.exit(2)
print(tag)
PY
}

download_release_asset() { # download_release_asset URL DEST -> 0 ok, 2 not-found (404), 1 error
  python3 - "$1" "$2" <<'PY'
import shutil
import sys
import urllib.error
import urllib.request

url, dest = sys.argv[1], sys.argv[2]
req = urllib.request.Request(url, headers={"User-Agent": "tailpulse-installer"})
try:
    with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)
except urllib.error.HTTPError as exc:
    sys.exit(2 if exc.code == 404 else 1)
except OSError:
    sys.exit(1)
PY
}

# 1. Get the source: use the checkout this script lives in, or download it.
SRC=""
SELF="${BASH_SOURCE[0]:-}"
if [[ -n "$SELF" && -f "$SELF" && -f "$(dirname "$SELF")/app/server.py" ]]; then
  SRC="$(cd "$(dirname "$SELF")" && pwd)"
  REF="${TAILPULSE_REF:-local}"
else
  command -v curl >/dev/null || command -v wget >/dev/null || die "curl or wget is required to download tailpulse."
  if [[ -n "${TAILPULSE_REF:-}" ]]; then
    REF="$TAILPULSE_REF"
  else
    rc=0
    REF="$(latest_release)" || rc=$?
    if [[ "$rc" -eq 2 ]]; then
      warn "No stable GitHub Release found for $REPO; falling back to main."
      REF="main"
    elif [[ "$rc" -ne 0 ]]; then
      die "Couldn't query GitHub Releases for $REPO (network error or rate limit). Retry later, or set TAILPULSE_REF=main."
    fi
  fi
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  mkdir -p "$TMP/src"
  if [[ "$REF" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    archive="$TMP/tailpulse-$REF.tar.gz"
    sums="$TMP/SHA256SUMS.txt"
    release_base="https://github.com/$REPO/releases/download/$REF"
    rc_arch=0
    download_release_asset "$release_base/tailpulse-$REF.tar.gz" "$archive" || rc_arch=$?
    rc_sums=0
    if [[ "$rc_arch" -eq 0 ]]; then
      download_release_asset "$release_base/SHA256SUMS.txt" "$sums" || rc_sums=$?
    fi
    if [[ "$rc_arch" -eq 0 && "$rc_sums" -eq 0 ]]; then
      python3 - "$archive" "$sums" "tailpulse-$REF.tar.gz" <<'PY' || die "Checksum verification failed for tailpulse-$REF.tar.gz."
import hashlib
import hmac
import sys

archive, sums, name = sys.argv[1:]
expected = None
with open(sums, encoding="utf-8") as handle:
    for line in handle:
        parts = line.split()
        if len(parts) >= 2:
            entry = parts[1].lstrip("*")
            if entry.startswith("./"):
                entry = entry[2:]
            if entry == name:
                expected = parts[0].lower()
                break
if not expected:
    sys.exit(1)
digest = hashlib.sha256()
with open(archive, "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
sys.exit(0 if hmac.compare_digest(digest.hexdigest().lower(), expected) else 1)
PY
      tar -xzf "$archive" -C "$TMP/src" --strip-components=1
    elif [[ "$rc_arch" -eq 2 || "$rc_sums" -eq 2 ]]; then
      rm -f "$archive" "$sums"
      warn "Release $REF has no verified archive assets (404); downloading source tarball instead."
      http_get "https://codeload.github.com/$REPO/tar.gz/$REF" | tar -xz -C "$TMP/src" --strip-components=1
    else
      die "Failed to download release assets for $REF. Retry later, or set TAILPULSE_REF=main."
    fi
  else
    http_get "https://codeload.github.com/$REPO/tar.gz/$REF" | tar -xz -C "$TMP/src" --strip-components=1
  fi
  SRC="$TMP/src"
fi

step "Installing tailpulse ($REF)"

# 2. Copy the app (keeps an existing venv across updates).
if [[ "$OS" == Linux ]]; then
  systemctl --user stop tailpulse >/dev/null 2>&1 || true
else
  launchctl bootout "$DOMAIN/io.tailpulse.agent" >/dev/null 2>&1 ||
    launchctl unload "$PLIST" >/dev/null 2>&1 || true
fi
mkdir -p "$APP_DIR" "$CONF_DIR" "$BIN_DIR"
rm -rf "$APP_DIR/app"
cp -r "$SRC/app" "$APP_DIR/app"
install -m 755 "$SRC/bin/tailpulse" "$BIN_DIR/tailpulse"
ok "Files installed to $APP_DIR"

# 3. Python + psutil: system psutil if present, otherwise a private venv.
has_psutil() { "$1" -c 'import psutil' >/dev/null 2>&1; }
PY=""
if [[ -x "$APP_DIR/.venv/bin/python" ]] && has_psutil "$APP_DIR/.venv/bin/python"; then
  PY="$APP_DIR/.venv/bin/python"
elif has_psutil python3; then
  PY="$(command -v python3)"
else
  step "Installing psutil into a private virtualenv"
  rm -rf "$APP_DIR/.venv"
  if command -v uv >/dev/null && uv venv -q "$APP_DIR/.venv" && uv pip install -q --python "$APP_DIR/.venv/bin/python" psutil; then
    PY="$APP_DIR/.venv/bin/python"
  elif python3 -m venv "$APP_DIR/.venv" >/dev/null 2>&1 && "$APP_DIR/.venv/bin/python" -m pip install -q --disable-pip-version-check psutil; then
    PY="$APP_DIR/.venv/bin/python"
  else
    rm -rf "$APP_DIR/.venv"
    die "Couldn't install psutil. Install it with your package manager, then re-run:
    Debian/Ubuntu:  sudo apt install python3-psutil
    Fedora:         sudo dnf install python3-psutil
    Arch:           sudo pacman -S python-psutil
    openSUSE:       sudo zypper install python3-psutil"
  fi
fi
# A wrapper, not a symlink: a venv's python must be started by its real path.
rm -f "$APP_DIR/python"
printf '#!/bin/bash\nexec %q "$@"\n' "$PY" > "$APP_DIR/python"
chmod 755 "$APP_DIR/python"
ok "Using $("$PY" -c 'import sys, psutil; print(f"Python {sys.version.split()[0]}, psutil {psutil.__version__}")')"

# 4. Config: pick a free local port the first time.
touch "$CONF"
set_conf() {
  local t; t="$(mktemp "$CONF_DIR/.env.XXXXXX")"
  grep -v "^$1=" "$CONF" > "$t" || true
  printf '%s=%s\n' "$1" "$2" >> "$t"
  mv "$t" "$CONF"
}
port_free() { python3 -c 'import socket,sys; s=socket.socket(); s.bind(("127.0.0.1", int(sys.argv[1])))' "$1" 2>/dev/null; }
if [[ -n "${TAILPULSE_PORT:-}" ]]; then set_conf TAILPULSE_PORT "$TAILPULSE_PORT"
elif ! grep -q '^TAILPULSE_PORT=' "$CONF"; then
  p=61210; while ! port_free "$p"; do p=$((p + 1)); done
  set_conf TAILPULSE_PORT "$p"
fi
[[ -n "${TAILPULSE_HTTPS_PORT:-}" ]] && set_conf TAILPULSE_HTTPS_PORT "$TAILPULSE_HTTPS_PORT"
for key in TAILPULSE_WEB_UPDATE TAILPULSE_UPDATE_CHECK TAILPULSE_UPDATE_INTERVAL TAILPULSE_REPO; do
  val="$(printenv "$key" 2>/dev/null || true)"
  if [[ -n "$val" ]]; then
    set_conf "$key" "$val"
  fi
done
if [[ "$mode" == peer ]]; then
  set_conf TAILPULSE_HUB 0
  set_conf TAILPULSE_BIND tailscale
else
  set_conf TAILPULSE_HUB "${TAILPULSE_HUB:-1}"
  set_conf TAILPULSE_BIND "${TAILPULSE_BIND:-localhost}"
fi

# 5. Start the user service.
if [[ "$OS" == Linux ]]; then
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/tailpulse.service" <<EOF
[Unit]
Description=tailpulse - phone-first system monitor (https://github.com/$REPO)
After=network-online.target

[Service]
EnvironmentFile=-$CONF
ExecStart="$APP_DIR/python" "$APP_DIR/app/server.py"
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now tailpulse >/dev/null 2>&1
  # Keep it running after logout and start it at boot.
  if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]]; then
    loginctl enable-linger "$USER" >/dev/null 2>&1 \
      || warn "Couldn't enable lingering. tailpulse will only run while you're logged in. Fix: sudo loginctl enable-linger $USER"
  fi
else
  LOG="$HOME/Library/Logs/tailpulse.log"
  mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
  {
    printf '#!/bin/bash\nCONF=%q\nAPP_DIR=%q\n' "$CONF" "$APP_DIR"
    cat <<'EOF'
set -a
[ -f "$CONF" ] && . "$CONF"
set +a
exec "$APP_DIR/python" "$APP_DIR/app/server.py"
EOF
  } > "$APP_DIR/run.sh"
  chmod 755 "$APP_DIR/run.sh"
  python3 - "$PLIST" "$APP_DIR/run.sh" "$LOG" <<'PY'
import plistlib
import sys

plist, launcher, log = sys.argv[1:]
with open(plist, "wb") as f:
    plistlib.dump({
        "Label": "io.tailpulse.agent",
        "ProgramArguments": [launcher],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
PY
  launchctl bootstrap "$DOMAIN" "$PLIST" || launchctl load -w "$PLIST"
fi

# 6. Wait until it answers.
# shellcheck source=/dev/null
. "$CONF"
ts_bin() {
  command -v tailscale && return
  local mac=/Applications/Tailscale.app/Contents/MacOS/Tailscale
  if [[ "$OS" == Darwin && -x "$mac" ]]; then echo "$mac"; else return 1; fi
}
ready=0
for ((attempt = 0; attempt < 20; attempt++)); do
  if python3 - "$TAILPULSE_PORT" 2>/dev/null <<'PY'
import sys
from http.client import HTTPConnection

conn = HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=1)
conn.request("GET", "/api/now")
sys.exit(conn.getresponse().status != 200)
PY
  then
    ready=1
    break
  fi
  sleep 0.5
done
[[ "$ready" == 1 ]] || die "The service failed to answer. See: $BIN_DIR/tailpulse logs"
ok "Service running on http://127.0.0.1:$TAILPULSE_PORT"

# 7. Publish to the tailnet if Tailscale is connected.
echo
if [[ "$mode" == peer ]]; then
  ts_ip=""
  if ts="$(ts_bin)"; then
    ts_ip="$("$ts" ip -4 2>/dev/null | head -n 1)" || true
  fi
  if [[ -n "$ts_ip" ]]; then
    echo "  Peer endpoint: ${B}http://$ts_ip:$TAILPULSE_PORT${N}"
    echo "  Your hub can auto-discover this peer. No 'tailscale serve' needed."
  else
    echo "  Connect Tailscale, then run 'tailpulse restart' and 'tailpulse url' for the peer endpoint."
  fi
else
  "$BIN_DIR/tailpulse" share || true
fi

case ":$PATH:" in *":$BIN_DIR:"*) ;; *) echo; warn "$BIN_DIR is not on your PATH. Add it to use the 'tailpulse' command." ;; esac
echo
echo "Manage it with: ${B}tailpulse status${N} | url | share | logs | update | uninstall"
