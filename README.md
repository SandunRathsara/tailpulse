<div align="center">

<img src="app/web/icon-192.png" width="96" height="96" alt="tailpulse app icon">

# tailpulse

**A beautiful, phone-first system monitor for your Tailscale network.**

Check your server, homelab, Raspberry Pi or laptop from your iPhone or Android phone. Live CPU, memory, temperature, battery, network, disks, processes and Docker containers, installed as an app on your home screen, private to your tailnet.

[![License: MIT](https://img.shields.io/badge/license-MIT-7aa2ff.svg)](LICENSE)
[![CI](https://github.com/SandunRathsara/tailpulse/actions/workflows/ci.yml/badge.svg)](https://github.com/SandunRathsara/tailpulse/actions/workflows/ci.yml)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-5ee6b8.svg)
![Works with Tailscale](https://img.shields.io/badge/works%20with-Tailscale-b48cff.svg)

<img src="docs/screenshot-hero.png" width="300" alt="tailpulse dashboard on an iPhone: CPU, memory, temperature and battery gauges with a live CPU history chart">
&nbsp;&nbsp;
<img src="docs/screenshot-full.png" width="300" alt="tailpulse full dashboard: network chart, top processes, storage usage and Docker containers">

</div>

```bash
curl -fsSL https://raw.githubusercontent.com/SandunRathsara/tailpulse/main/install.sh | bash
```

One command. No root, no Docker, no database, no account. If Tailscale is connected, you get an HTTPS link that opens on every device in your tailnet, and nowhere else.

---

## Why tailpulse?

Monitoring tools like Glances, Netdata and Grafana are powerful, but on a phone they're dense, desktop-shaped dashboards. tailpulse does one thing: shows how your machine is doing *right now*, designed for a phone screen first.

- **Made for phones.** Big gauges, smooth charts, dark glass design. Installs as a PWA, so it opens full-screen from your home screen like a native app.
- **Private by default.** It listens on `127.0.0.1` only. Tailscale's `tailscale serve` publishes it over HTTPS to your tailnet: no open ports, no port forwarding, no public exposure, no login page to secure.
- **Tiny.** One Python file plus one HTML file. Uses about 25 MB of RAM and under 1% of total CPU on a typical 8-thread machine. The only dependency is `psutil`.
- **Zero config.** The installer picks free ports, sets up a systemd user service that starts at boot, and gets an HTTPS certificate through Tailscale.

## What it shows

| | |
|---|---|
| **CPU** | Total usage, 5-minute history chart, per-core bars, clock speed, load averages |
| **Memory** | Used / total (excluding file cache), swap |
| **Temperature** | CPU package and hottest core. Supports Intel (`coretemp`), AMD (`k10temp`, `zenpower`) and Raspberry Pi / ARM (`cpu_thermal`) |
| **Battery** | Charge, charging state, power draw in watts, time remaining. On machines without a battery, this gauge shows root disk usage |
| **Network** | Live download/upload speed chart across physical interfaces |
| **Disk** | Usage per filesystem, read/write throughput |
| **Processes** | Top 6 by CPU, with memory |
| **Docker** | Every container with its state (running, exited) and uptime |

Gauges turn red when something needs attention: CPU or memory above 90%, temperature above 85 °C, battery below 15%, disk above 85%. A **Live / Offline** badge tells you at a glance whether the machine is reachable.

## Install

### Requirements

- Linux with systemd (Ubuntu, Debian, Fedora, Arch, Raspberry Pi OS, openSUSE, ...)
- Python 3.8+
- [Tailscale](https://tailscale.com/download) to reach it from your phone (optional at install time)

### One-liner

```bash
curl -fsSL https://raw.githubusercontent.com/SandunRathsara/tailpulse/main/install.sh | bash
```

### Or read it first

```bash
git clone https://github.com/SandunRathsara/tailpulse.git
cd tailpulse
less install.sh   # it's short
./install.sh
```

Run it as your normal user, **not** with `sudo`. When it finishes, it prints the link:

```
✓ Service running on http://127.0.0.1:61210
✓ Published to your tailnet (tailnet only, not public):

    https://your-machine.your-tailnet.ts.net:8456
```

### What the installer does

1. Copies the app to `~/.local/share/tailpulse` and the `tailpulse` command to `~/.local/bin`.
2. Uses your system's `psutil` if you have it, otherwise installs it into a private virtualenv (it uses `uv` if available).
3. Creates and starts the systemd **user** service `tailpulse.service`, and enables lingering so it runs at boot without you logging in.
4. If Tailscale is connected, runs `tailscale serve --bg --https=8456 http://127.0.0.1:61210`. It never uses Tailscale Funnel, so nothing becomes public. If 8456 is taken by something else, it picks the next free port.

If Tailscale isn't installed or connected yet, tailpulse still runs locally. Connect Tailscale whenever you're ready and run `tailpulse share`.

## Add it to your phone

Make sure the Tailscale app is connected on your phone, then open the link.

- **iPhone / iPad:** open it in **Safari** → Share → **Add to Home Screen**.
- **Android:** open it in **Chrome** → ⋮ menu → **Install app** (or *Add to Home screen*).

The app is named after your machine, so you can install one for each server and tell them apart.

## Commands

```text
tailpulse status            Show whether it's running and where to open it
tailpulse url               Print the URL to open on your phone
tailpulse share [--port N]  Publish to your tailnet (HTTPS, tailnet only)
tailpulse unshare           Stop publishing to the tailnet (keeps running locally)
tailpulse logs              Follow the service logs
tailpulse restart           Restart the service
tailpulse update            Update to the latest version
tailpulse uninstall         Remove tailpulse completely
```

## Configuration

Settings live in `~/.config/tailpulse/env`:

| Variable | Default | Meaning |
|---|---|---|
| `TAILPULSE_PORT` | `61210` (or next free) | Local port, bound to `127.0.0.1` |
| `TAILPULSE_HTTPS_PORT` | `8456` (or next free) | Port on your tailnet |
| `TAILPULSE_DOCKER_SOCK` | `/var/run/docker.sock` | Docker socket for the containers card |

You can also pass them to the installer, for example `TAILPULSE_HTTPS_PORT=443 ./install.sh` to use `https://your-machine.ts.net` with no port. Run `tailpulse restart` after editing the file.

## How it works

```
Phone (PWA) ──HTTPS, tailnet only──▶ tailscale serve ──▶ 127.0.0.1:61210  server.py
                                                                ├─ sampler: reads the system every 2 s
                                                                └─ HTTP:    /api/now, /api/history, the app
```

- `app/server.py` samples the machine every 2 seconds with `psutil` and keeps the last 5 minutes in memory. Nothing is written to disk.
- Requests only read the latest snapshot, so ten open phones cost the same as one.
- `app/web/index.html` is the whole UI: plain HTML, CSS and SVG, no framework and no build step. It polls `/api/now` every 2 seconds and pauses when the app is in the background.
- A service worker caches the app shell, so it opens instantly and shows **Offline** instead of an error page when the machine is unreachable. Live data is never cached.

### API

| Endpoint | Returns |
|---|---|
| `GET /api/now` | The latest full snapshot (JSON) |
| `GET /api/history` | Up to 150 points of `{t, cpu, mem, temp, rx, tx}` |

Handy for scripts: `curl -s $(tailpulse url)/api/now | jq .cpu`

## Security

- tailpulse binds to `127.0.0.1` only and is never reachable from your LAN or the internet directly.
- Access control is your tailnet: only your devices (and anyone you share the machine with) can open it. Use [Tailscale ACLs](https://tailscale.com/kb/1018/acls) to restrict it further.
- It's read-only. There are no buttons that change anything on the machine.
- **Don't publish it with Tailscale Funnel.** There's no login, and it shows process names and system details.
- It runs as your user, not root, with `NoNewPrivileges`. To show containers, your user must be in the `docker` group. Otherwise the card is hidden.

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

Check that Tailscale is connected on the phone, and that the machine is awake. On the machine, run `tailpulse status`.
</details>

<details>
<summary><b>"Couldn't install psutil"</b></summary>

Your Python may be missing `venv`. Install psutil from your package manager and re-run the installer:
`sudo apt install python3-psutil` · `sudo dnf install python3-psutil` · `sudo pacman -S python-psutil`
</details>

<details>
<summary><b>No temperature shown</b></summary>

Virtual machines and some cloud servers don't expose sensors. On bare metal, installing `lm-sensors` and running `sudo sensors-detect` usually helps.
</details>

## FAQ

**Does it work without Tailscale?** Yes, at `http://127.0.0.1:61210` on the machine itself. To open it from other devices, Tailscale is the supported way. You can also put your own reverse proxy in front of it, but add authentication.

**Can I monitor several machines?** Install tailpulse on each one. Each gets its own link and its own home-screen app named after the machine.

**Does it keep long-term history?** No. It's built for "how is it doing right now" and keeps 5 minutes in memory. For long-term metrics and alerting, use Prometheus + Grafana, Netdata or Beszel alongside it.

**macOS or Windows?** Not yet. The server is plain Python and psutil, so ports are possible. Contributions welcome.

**How does it compare with Glances, Netdata, Dashdot or Beszel?** They're great tools with more features. tailpulse is smaller and focuses on a polished phone experience, with Tailscale-native setup in one command.

## Development

```bash
python3 app/server.py --demo   # fake data, no psutil needed: http://127.0.0.1:61210
python3 app/server.py          # real data (needs psutil)
```

Edit `app/web/index.html` and reload. The screenshots in `docs/` are taken from `--demo` mode at 390×844.

Issues and pull requests are welcome. Please keep it small: no runtime dependencies beyond `psutil`, and no build step.

## Uninstall

```bash
tailpulse uninstall
```

This stops the service, removes the `tailscale serve` entry it created and deletes its files.

## License

[MIT](LICENSE) © Sandun Rathsara

<sub>tailpulse is an independent project and is not affiliated with Tailscale Inc. "Tailscale" is a trademark of Tailscale Inc.</sub>
