#!/usr/bin/env bash
# tailpulse installer: https://github.com/SandunRathsara/tailpulse
#
#   curl -fsSL https://raw.githubusercontent.com/SandunRathsara/tailpulse/main/install.sh | bash
#
# Installs into your home directory (no root needed), runs as a systemd user
# service on 127.0.0.1, and publishes it to your tailnet if Tailscale is connected.
# Re-run it any time to update. Environment overrides:
#   TAILPULSE_PORT=61210        local port (127.0.0.1 only)
#   TAILPULSE_HTTPS_PORT=8456   tailnet HTTPS port
#   TAILPULSE_REF=main          git branch or tag to install
set -euo pipefail

REPO="SandunRathsara/tailpulse"
REF="${TAILPULSE_REF:-main}"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/tailpulse"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/tailpulse"
CONF="$CONF_DIR/env"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
BIN_DIR="$HOME/.local/bin"

if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' N=$'\e[0m'; else B="" G="" Y="" R="" N=""; fi
step() { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s!%s %s\n' "$Y" "$N" "$*" >&2; }
die()  { printf '%s✗%s %s\n' "$R" "$N" "$*" >&2; exit 1; }

[[ "$(uname -s)" == Linux ]] || die "tailpulse supports Linux only."
[[ $EUID -ne 0 ]] || die "Run this as your normal user, not root. It installs into your home directory."
command -v systemctl >/dev/null || die "systemd is required."
systemctl --user show-environment >/dev/null 2>&1 || die "Can't reach your systemd user session. Log in directly (or over SSH) as $USER and try again."
command -v python3 >/dev/null || die "python3 is required. Install it with your package manager."
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required."

step "Installing tailpulse ($REF)"

# 1. Get the source: use the checkout this script lives in, or download it.
SRC=""
SELF="${BASH_SOURCE[0]:-}"
if [[ -n "$SELF" && -f "$SELF" && -f "$(dirname "$SELF")/app/server.py" ]]; then
  SRC="$(cd "$(dirname "$SELF")" && pwd)"
else
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  URL="https://codeload.github.com/$REPO/tar.gz/$REF"
  if command -v curl >/dev/null; then curl -fsSL "$URL" | tar -xz -C "$TMP" --strip-components=1
  elif command -v wget >/dev/null; then wget -qO- "$URL" | tar -xz -C "$TMP" --strip-components=1
  else die "curl or wget is required to download tailpulse."; fi
  SRC="$TMP"
fi

# 2. Copy the app (keeps an existing venv across updates).
systemctl --user stop tailpulse >/dev/null 2>&1 || true
mkdir -p "$APP_DIR" "$CONF_DIR" "$UNIT_DIR" "$BIN_DIR"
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
printf '#!/bin/sh\nexec "%s" "$@"\n' "$PY" > "$APP_DIR/python"
chmod 755 "$APP_DIR/python"
ok "Using $("$PY" -c 'import sys, psutil; print(f"Python {sys.version.split()[0]}, psutil {psutil.__version__}")')"

# 4. Config: pick a free local port the first time.
touch "$CONF"
set_conf() { local t; t="$(mktemp)"; grep -v "^$1=" "$CONF" > "$t" || true; echo "$1=$2" >> "$t"; mv "$t" "$CONF"; }
port_free() { python3 -c 'import socket,sys; s=socket.socket(); s.bind(("127.0.0.1", int(sys.argv[1])))' "$1" 2>/dev/null; }
if [[ -n "${TAILPULSE_PORT:-}" ]]; then set_conf TAILPULSE_PORT "$TAILPULSE_PORT"
elif ! grep -q '^TAILPULSE_PORT=' "$CONF"; then
  p=61210; while ! port_free "$p"; do p=$((p + 1)); done
  set_conf TAILPULSE_PORT "$p"
fi
[[ -n "${TAILPULSE_HTTPS_PORT:-}" ]] && set_conf TAILPULSE_HTTPS_PORT "$TAILPULSE_HTTPS_PORT"

# 5. systemd user service.
cat > "$UNIT_DIR/tailpulse.service" <<EOF
[Unit]
Description=tailpulse - phone-first system monitor (https://github.com/$REPO)
After=network-online.target

[Service]
EnvironmentFile=-$CONF
ExecStart=$APP_DIR/python $APP_DIR/app/server.py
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

# 6. Wait until it answers.
# shellcheck source=/dev/null
. "$CONF"
for _ in $(seq 1 20); do
  python3 -c 'import sys, urllib.request; urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/now", timeout=1)' "$TAILPULSE_PORT" 2>/dev/null && break
  sleep 0.5
done
systemctl --user is-active --quiet tailpulse || die "The service failed to start. See: journalctl --user -u tailpulse"
ok "Service running on http://127.0.0.1:$TAILPULSE_PORT"

# 7. Publish to the tailnet if Tailscale is connected.
echo
"$BIN_DIR/tailpulse" share || true

case ":$PATH:" in *":$BIN_DIR:"*) ;; *) echo; warn "$BIN_DIR is not on your PATH. Add it to use the 'tailpulse' command." ;; esac
echo
echo "Manage it with: ${B}tailpulse status${N} | url | share | logs | update | uninstall"
