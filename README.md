<div align="center">

<img src="app/web/icon-192.png" width="96" height="96" alt="tailpulse app icon">

# tailpulse

**A beautiful, phone-first system monitor for your Tailscale network.**

Check your whole Tailscale fleet from your iPhone or Android phone. A single tailpulse hub brings your Linux, macOS and Windows peers together on the **Fleet Overview** home screen. Tap any device to see its live metrics, or run tailpulse standalone to monitor a single machine.

[![License: MIT](https://img.shields.io/badge/license-MIT-7aa2ff.svg)](LICENSE)
[![CI](https://github.com/SandunRathsara/tailpulse/actions/workflows/ci.yml/badge.svg)](https://github.com/SandunRathsara/tailpulse/actions/workflows/ci.yml)
![Platforms: Linux, macOS, Windows](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-5ee6b8.svg)
![Works with Tailscale](https://img.shields.io/badge/works%20with-Tailscale-b48cff.svg)

<img src="docs/screenshot-hero.png" width="300" alt="tailpulse dashboard on an iPhone: CPU, memory, temperature and battery gauges with a live CPU history chart">
&nbsp;&nbsp;
<img src="docs/screenshot-full.png" width="300" alt="tailpulse full dashboard: network chart, top processes, storage usage and Docker containers">

</div>

```bash
curl -fsSL https://raw.githubusercontent.com/SandunRathsara/tailpulse/main/install.sh | bash
```

Run this as your normal user on Linux or macOS. With Tailscale connected and Serve configured, you get a private HTTPS link for your tailnet. No Docker or database needed.

---

## Why tailpulse?

- **Made for phones.** Big gauges, smooth charts, dark glass design. Installs as a PWA, so it opens full-screen from your home screen like a native app.
- **Private by default.** The hub listens on loopback and uses Tailscale Serve for HTTPS. Peers can use their Tailscale IPs directly.
- **Lightweight.** Metrics stay in memory, and `psutil` is the only Python dependency.
- **Automatic discovery.** The hub finds compatible tailpulse peers on your tailnet and shows which devices are live, stale or offline.

## What it shows

| | |
|---|---|
| **CPU** | Total usage, 5-minute history chart, per-core bars, clock speed, load averages |
| **Memory** | Used / total (excluding file cache), swap |
| **Temperature** | CPU package and core temps on Linux (`coretemp`, `k10temp`, `zenpower`, `cpu_thermal`) and Apple Silicon macOS (IOKit HID sensors) |
| **Battery** | Charge, plugged in / unplugged, charging state, power draw in watts, time remaining. On machines without a battery, this gauge shows root disk usage |
| **Network** | Live download/upload speed chart across physical interfaces |
| **Disk** | Usage per filesystem, read/write throughput |
| **Processes** | Top 6 by CPU, with memory |
| **Docker** | Every container with its state (running, exited) and uptime |

Gauges highlight readings that need attention. Device badges show which machines are live, stale or offline.

## Install

### Requirements

- Python 3.8+ on Linux with systemd, macOS or Windows.
- [Tailscale](https://tailscale.com/download) for fleet monitoring and phone access. The local dashboard works without it.

### Install the hub on Linux or macOS

Use the one-liner above or run the installer from a checkout.

```bash
git clone https://github.com/SandunRathsara/tailpulse.git
cd tailpulse
./install.sh
```

Hub mode is the default (`--hub`). By default the installer puts the app in `~/.local/share/tailpulse` and the CLI in `~/.local/bin`. It sets up a `systemd --user` service on Linux or a `launchd` LaunchAgent on macOS. On Linux it also tries to enable lingering so the service can run after logout.

With Tailscale 1.52+ connected and HTTPS enabled, the installer uses `tailscale serve` to publish the local dashboard and prints a link like `https://your-machine.your-tailnet.ts.net:8456`. If you connect Tailscale later, run `tailpulse share` to publish it.

### Add peers

On each Linux or macOS peer, run this from a tailpulse checkout as your normal user.

```bash
./install.sh --peer
```

Peer mode uses the same user service as hub mode. It adds an HTTP listener at the machine's Tailscale IPv4 address (typically `http://100.x.y.z:61210`) over the WireGuard tunnel. Peers can skip `tailscale serve`.

On Windows, run the PowerShell installer from a checkout in a regular, non-admin terminal.

```powershell
.\install.ps1
```

Windows defaults to peer mode. The installer creates a private virtual environment under `%LOCALAPPDATA%\tailpulse\` and starts `pythonw.exe` at sign-in via a per-user Scheduled Task, with a Startup folder shortcut as a fallback. The peer binds to its Tailscale IP. If Windows Firewall blocks the port, the installer prints an optional rule scoped to the Tailscale interface and selected TCP port. Run that command in an elevated PowerShell window if needed.

The hub also automatically discovers reachable existing Linux tailpulse installs published through Tailscale Serve on HTTPS port `8456`. For peers on other ports, add the endpoint with `tailpulse peers add` or configure the probe ports below.

## Add it to your phone

Make sure the Tailscale app is connected on your phone, then open the hub's HTTPS link.

- **iPhone / iPad:** open it in **Safari** → Share → **Add to Home Screen**.
- **Android:** open it in **Chrome** → ⋮ menu → **Install app** (or *Add to Home screen*).

One home-screen shortcut opens the whole fleet. Tap a device to open its dashboard.

## Commands

Use `tailpulse` on Linux, macOS and Windows. On Windows, `tailpulse.cmd` launches `tailpulse.ps1`.

```text
tailpulse status                                   Show service status and URLs
tailpulse url                                      Print the URL
tailpulse logs                                     Follow the service logs
tailpulse restart                                  Restart the service
tailpulse uninstall                                Remove the app and its settings
tailpulse version                                  Print the installed version
tailpulse update [--check | --ref REF]             Update to the latest stable release

tailpulse peers list                               List devices, falling back to configured peers
tailpulse peers add <host-or-url> [--name <alias>]  Add a manual peer
tailpulse peers remove <id-or-host>                 Remove a manual entry
tailpulse peers hide <id-or-host>                   Skip a peer in auto-discovery
tailpulse peers unhide <id-or-host>                 Allow auto-discovery again
```

Run peer management commands on the hub. `tailpulse peers` defaults to `list`. A bare host passed to `peers add` uses HTTP on port `61210`. For example, `tailpulse peers add 100.101.102.103 --name Workshop`.

Linux and macOS also support these commands.

```text
tailpulse share [--port N]  Publish over HTTPS with Tailscale Serve
tailpulse unshare           Remove the Tailscale Serve entry
```

Fresh installs (`install.sh` / `install.ps1`) and `tailpulse update` default to the latest stable GitHub Release with SHA256 verification. Set `TAILPULSE_REF=main` or pass `--ref main` (`-Ref main` to `install.ps1`) to install bleeding-edge `main`. Use `tailpulse update --check` to check for a newer release without installing it.

## Configuration

The `env` and `peers.json` files live in `~/.config/tailpulse/` on Linux and macOS (or `$XDG_CONFIG_HOME/tailpulse/` if set), and `%APPDATA%\tailpulse\` on Windows.

### `env`

| Variable | Default | Meaning |
|---|---|---|
| `TAILPULSE_HUB` | `1` in hub mode, `0` in peer mode | Set to `0` to disable peer discovery and polling while keeping local monitoring |
| `TAILPULSE_BIND` | `localhost` in hub mode, `tailscale` in peer mode | `tailscale` adds a listener on the detected Tailscale IPv4 address when the primary listener uses a loopback host |
| `TAILPULSE_HOST` | `127.0.0.1` | Primary listen address. Leave this at the default for the installed CLI and Serve setup |
| `TAILPULSE_PORT` | `61210` (installer starts here when choosing a free port) | HTTP port for the local listener and the optional Tailscale IP listener |
| `TAILPULSE_HTTPS_PORT` | `8456` (Serve starts here when choosing a free port) | HTTPS port used by `tailpulse share` on Linux and macOS |
| `TAILPULSE_PEERS_FILE` | `peers.json` in the config directory | Override the path to the hub's peer settings |
| `TAILPULSE_PROBE_HTTP_PORTS` | `61210` | Comma-separated HTTP ports to probe on Tailscale IPv4 addresses |
| `TAILPULSE_PROBE_HTTPS_PORTS` | `8456` | Comma-separated HTTPS ports to probe on peer DNS names |
| `TAILPULSE_DOCKER_SOCK` | `/var/run/docker.sock` on Linux | Docker socket override on Linux and macOS. macOS checks several common sockets by default. Windows uses the Docker CLI |
| `TAILPULSE_WEB_UPDATE` | `1` | Set to `0` to disable web-triggered self-updates and remote peer updates (`POST /api/update*` returns `403`) |
| `TAILPULSE_UPDATE_CHECK` | `1` | Set to `0` to disable background GitHub release polling |
| `TAILPULSE_UPDATE_INTERVAL` | `21600` (min `300`) | Seconds between background GitHub release checks |

Run `tailpulse restart` after editing `env`. For hub installs on Linux or macOS, you can also choose the Serve port at install time, for example `TAILPULSE_HTTPS_PORT=443 ./install.sh`.

### `peers.json`

```json
{
  "auto_discover": true,
  "probe_http_ports": [61210],
  "probe_https_ports": [8456],
  "ignore": ["spare-laptop"],
  "peers": [
    {"id": "workshop", "name": "Workshop", "url": "http://100.101.102.103:61211"}
  ]
}
```

Set `auto_discover` to `false` to use only the manual `peers` list. Put hostnames, tailnet DNS names or Tailscale IPs in `ignore` to skip them during discovery. If a probe port list is present, it takes precedence over the matching environment variable. An empty list disables probes for that protocol. The hub reloads this file on its next scan.

## How it works

```text
Phone (PWA) --HTTPS--> tailscale serve --> Hub (local sampler + peer poller)
                                          |--> Peers (:61210 HTTP over WireGuard)
                                          `--> Peers (:8456 HTTPS via Serve)
```

- Each machine samples its own metrics every 2 seconds with `psutil` and keeps about 5 minutes of history in memory.
- The hub scans Tailscale for peers every 30 seconds and fetches their snapshots in the background. The phone reads the hub's cached snapshots and history.
- `app/web/index.html` uses plain HTML, CSS and JavaScript. It polls the fleet and device APIs while visible. The service worker caches the app shell for offline use and skips live API responses.

### API

| Endpoint | Returns |
|---|---|
| `GET /api/now` | The latest full JSON snapshot for the local machine |
| `GET /api/history` | Up to 150 local points of `{t, cpu, mem, temp, rx, tx}` |
| `GET /api/devices` | Hub status and the device list, including snapshots and CPU sparklines |
| `GET /api/devices/<id>/now` | Latest snapshot for one device, with metadata in `_device` |
| `GET /api/devices/<id>/history` | Up to 150 history points for one device |
| `GET /api/update` | Current version, latest GitHub release, update availability, and self-update state. Add `?refresh=1` to force an immediate check |
| `POST /api/update` | Trigger a verified self-update on the local instance (requires `X-Tailpulse-Action: update`) |
| `POST /api/update/all` | Update outdated online peers first, then the hub (requires `X-Tailpulse-Action: update`) |
| `POST /api/devices/<id>/update` | Trigger an update on a specific peer (`422` for legacy peers without remote self-update; requires `X-Tailpulse-Action: update`) |

Use the `id` from the device list (`local` for the hub itself). Add `?refresh=1` to `/api/devices` to request a scan on an active hub. The response contains the current list while the scan runs in the background.

The web UI uses the update endpoints to show available versions, update the whole fleet or one device, and track restart progress.

For scripts, try `curl -s "$(tailpulse url)/api/now" | jq .cpu`.

## Security

- Hubs listen on loopback by default. Peer mode adds a listener bound to the detected Tailscale IPv4 address, guarded to `100.64.0.0/10` for direct access over WireGuard. The server rejects wildcard bind addresses.
- Anyone who can open the hub can see the metrics it collects from all peers. Use [Tailscale ACLs](https://tailscale.com/kb/1018/acls) to control access.
- Metrics remain read-only GET endpoints. A rescan refreshes discovery in memory. Self-update actions are POST-only with CSRF protection (`X-Tailpulse-Action: update` plus `Origin`/`Referer` host verification), downloads are pinned to official GitHub Release assets and verified against `SHA256SUMS.txt` before an atomic swap with `app.prev` rollback, git checkouts never self-update, and web updates can be disabled with `TAILPULSE_WEB_UPDATE=0`.
- The hub skips its own Tailscale entry and rejects snapshots that report its own device ID to avoid polling itself. Each peer response is capped at 512 KiB.
- **Don't publish it with Tailscale Funnel.** There's no login, and it shows process names and system details.
- tailpulse runs as your user. On Linux the service sets `NoNewPrivileges`. The containers card requires access to Docker.

## Troubleshooting

<details>
<summary><b>"Tailscale needs permission to let your user publish services"</b></summary>

`tailscale serve` must be allowed for non-root users. Run once:

```bash
sudo tailscale set --operator=$USER
tailpulse share
```
</details>

<details>
<summary><b>"HTTPS certificates are not enabled for your tailnet"</b></summary>

Enable **MagicDNS** and **HTTPS Certificates** in the [Tailscale admin console → DNS](https://login.tailscale.com/admin/dns), then run `tailpulse share`.
</details>

<details>
<summary><b>The page shows "Offline" on my phone</b></summary>

Check that Tailscale is connected on the phone and that the hub is awake. Run `tailpulse status` on the hub to check its service and URL.
</details>

<details>
<summary><b>A peer is missing from Fleet Overview</b></summary>

Check `tailpulse status` and `tailpulse url` on the peer, then use the rescan button on the hub. If the peer uses a port outside the discovery defaults, run `tailpulse peers add <url>` on the hub with the peer's full endpoint.
</details>

<details>
<summary><b>"Couldn't install psutil"</b></summary>

Your Python may be missing `venv`. Install psutil from your package manager and re-run the installer:
`sudo apt install python3-psutil` · `sudo dnf install python3-psutil` · `sudo pacman -S python-psutil`
</details>

<details>
<summary><b>No temperature shown</b></summary>

Temperature is available on Linux when the kernel exposes sensors, and on Apple Silicon Macs without root via IOKit HID sensors. On bare-metal Linux, installing `lm-sensors` and running `sudo sensors-detect` usually helps. Windows and Intel Macs show `–`.
</details>

## FAQ

**Does it work without Tailscale?** Yes. Open `http://127.0.0.1:61210` on the machine itself, using the configured port if it differs. Set `TAILPULSE_HUB=0` in `env` to turn off peer discovery and polling.

**Can I monitor several machines?** Yes. Install one hub, add tailpulse peers on the same tailnet, and open Fleet Overview from the hub's HTTPS link.

**Does it keep long-term history?** No. It's built for "how is it doing right now" and keeps 5 minutes in memory. For long-term metrics and alerting, use Prometheus + Grafana, Netdata or Beszel alongside it.

**Which platforms are supported?** Linux, macOS and Windows. Available metrics vary by platform and hardware. CPU temperatures work on Linux and Apple Silicon Macs (non-root IOKit sensors), while Windows, Intel Macs and VMs without sensors show `–`.

**How does it compare with Glances, Netdata, Dashdot or Beszel?** They're great tools with more features. tailpulse is smaller and focuses on a polished phone experience, with Tailscale-native setup in one command.

## Development

```bash
python3 app/server.py --demo   # fake data, no psutil needed: http://127.0.0.1:61210
python3 app/server.py          # real data (needs psutil)
```

Edit `app/web/index.html` and reload. The screenshots in `docs/` are taken from `--demo` mode at 390×844.

Issues and pull requests are welcome. Please keep it small: no runtime dependencies beyond `psutil`, and no build step.

### Releases

Cut releases from the Actions tab by running the manual **Release** workflow (`.github/workflows/release.yml`). It bumps `VERSION` in `app/metrics.py`, runs the 3-OS CI gate, builds reproducible archives with `SHA256SUMS.txt`, tags `vX.Y.Z`, and publishes the GitHub Release. See [`docs/release-and-updates.md`](docs/release-and-updates.md) for the full pipeline, update flow and security model.

## Uninstall

```bash
tailpulse uninstall
```

This stops the service and removes the installed files and settings. On Linux and macOS it also removes the matching Tailscale Serve entry if one is configured.

## License

[MIT](LICENSE) © Sandun Rathsara

<sub>tailpulse is an independent project and is not affiliated with Tailscale Inc. "Tailscale" is a trademark of Tailscale Inc.</sub>
