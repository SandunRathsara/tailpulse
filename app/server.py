#!/usr/bin/env python3
"""tailpulse: a tiny, phone-first system monitor for your Tailscale network.

Samples the machine every 2 s, keeps 5 minutes of history in memory, and serves
the web app plus a small JSON API on 127.0.0.1. `tailscale serve` publishes it
to your tailnet over HTTPS.

    python3 server.py           # monitor this machine
    python3 server.py --demo    # serve realistic fake data (for screenshots)

Environment: TAILPULSE_HOST (default 127.0.0.1), TAILPULSE_PORT (default 61210).
"""
import glob
import http.client
import json
import math
import os
import platform
import random
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.1.0"
HOST = os.environ.get("TAILPULSE_HOST", "127.0.0.1")
PORT = int(os.environ.get("TAILPULSE_PORT", "61210"))
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
DOCKER_SOCK = os.environ.get("TAILPULSE_DOCKER_SOCK", "/var/run/docker.sock")
INTERVAL = 2.0
HISTORY = deque(maxlen=150)  # 5 minutes at 2 s
SKIP_NICS = ("lo", "docker", "veth", "br-", "tailscale", "virbr", "vnet", "cni", "flannel", "zt", "wg")

state = {"now": {}}
lock = threading.Lock()


def read_sys(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def os_name():
    try:
        return platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
    except (OSError, AttributeError):
        return "Linux"


# --------------------------------------------------------------------------- #
# Real sampling (psutil)
# --------------------------------------------------------------------------- #

def temperatures(psutil):
    """CPU package temperature plus per-core temps, across Intel, AMD and ARM."""
    try:
        t = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return None, []
    pkg, cores = None, []
    for e in t.get("coretemp", []):  # Intel
        if e.label.startswith("Package"):
            pkg = e.current
        elif e.label.startswith("Core"):
            cores.append(round(e.current))
    for chip in ("k10temp", "zenpower"):  # AMD
        for e in t.get(chip, []):
            if pkg is None and e.label in ("Tctl", "Tdie", ""):
                pkg = e.current
            elif e.label.startswith("Tccd"):
                cores.append(round(e.current))
    for chip in ("cpu_thermal", "soc_thermal", "cpu-thermal"):  # Raspberry Pi, ARM SoCs
        if pkg is None and t.get(chip):
            pkg = t[chip][0].current
    if pkg is None:
        vals = [e.current for v in t.values() for e in v if e.current and 0 < e.current < 130]
        pkg = max(vals) if vals else None
    return pkg, cores


def battery(psutil):
    try:
        b = psutil.sensors_battery()
    except (AttributeError, OSError):
        b = None
    if not b:
        return None
    bats = sorted(glob.glob("/sys/class/power_supply/BAT*/"))
    base = bats[0] if bats else ""
    watts = None
    try:
        pw = read_sys(base + "power_now")
        cur, volt = read_sys(base + "current_now"), read_sys(base + "voltage_now")
        if pw:
            watts = int(pw) / 1e6
        elif cur and volt:
            watts = int(cur) * int(volt) / 1e12
    except ValueError:
        pass
    health = None
    for full, design in (("charge_full", "charge_full_design"), ("energy_full", "energy_full_design")):
        try:
            health = round(int(read_sys(base + full)) / int(read_sys(base + design)) * 100)
            break
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    secs = b.secsleft if isinstance(b.secsleft, int) and b.secsleft > 0 else None
    return {
        "percent": round(b.percent, 1),
        "plugged": bool(b.power_plugged),
        "status": read_sys(base + "status") or "",
        "secsleft": secs,
        "watts": round(watts, 1) if watts else None,
        "health": health,
    }


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2)
        self.sock.connect(self.unix_path)


def containers():
    """Docker containers via the Engine API, or None if Docker isn't reachable."""
    try:
        c = UnixHTTP(DOCKER_SOCK)
        c.request("GET", "/containers/json?all=1")
        data = json.loads(c.getresponse().read())
        c.close()
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return [
        {"name": x["Names"][0].lstrip("/"), "state": x["State"], "status": x["Status"], "image": x["Image"].split("/")[-1]}
        for x in data
    ]


def disks(psutil):
    seen, out = {}, []
    for p in psutil.disk_partitions(all=False):
        if p.fstype in ("squashfs", "overlay", "tmpfs") or p.mountpoint.startswith(("/var/", "/snap", "/run", "/proc", "/sys")):
            continue
        if p.device in seen and len(p.mountpoint) >= len(seen[p.device]):
            continue
        seen[p.device] = p.mountpoint
    for dev, mp in seen.items():
        try:
            u = psutil.disk_usage(mp)
        except OSError:
            continue
        out.append({"mount": mp, "device": dev.split("/")[-1], "total": u.total, "used": u.used, "percent": u.percent})
    out.sort(key=lambda d: (d["mount"] != "/", d["mount"]))
    return out


def sampler():
    import psutil

    ncpu = psutil.cpu_count() or 1

    def net_bytes():
        rx = tx = 0
        for nic, c in psutil.net_io_counters(pernic=True).items():
            if not nic.startswith(SKIP_NICS):
                rx += c.bytes_recv
                tx += c.bytes_sent
        return rx, tx

    def disk_bytes():
        c = psutil.disk_io_counters()
        return (c.read_bytes, c.write_bytes) if c else (0, 0)

    def top_processes(n=6):
        procs = []
        for p in psutil.process_iter(["name", "cpu_percent", "memory_info"]):
            i = p.info
            if i["cpu_percent"] is None:
                continue
            procs.append({
                "name": i["name"] or "?",
                "cpu": round(i["cpu_percent"] / ncpu, 1),
                "mem": i["memory_info"].rss if i["memory_info"] else 0,
            })
        procs.sort(key=lambda x: x["cpu"], reverse=True)
        return procs[:n]

    def freq():
        try:
            f = psutil.cpu_freq()
            return round(f.current) if f and f.current else None
        except (OSError, NotImplementedError, AttributeError):
            return None

    host, osn = platform.node(), os_name()
    psutil.cpu_percent(percpu=True)
    list(psutil.process_iter(["cpu_percent"]))
    prev_t, prev_net, prev_disk = time.time(), net_bytes(), disk_bytes()
    slow, slow_at = {}, 0.0
    time.sleep(INTERVAL)
    while True:
        t = time.time()
        dt = max(t - prev_t, 0.001)
        cores = psutil.cpu_percent(percpu=True)
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        net, dsk = net_bytes(), disk_bytes()
        rx, tx = max(0, net[0] - prev_net[0]) / dt, max(0, net[1] - prev_net[1]) / dt
        rd, wr = max(0, dsk[0] - prev_disk[0]) / dt, max(0, dsk[1] - prev_disk[1]) / dt
        prev_t, prev_net, prev_disk = t, net, dsk
        pkg, core_temps = temperatures(psutil)
        if t - slow_at > 10:  # cheap-but-not-free things every 10 s
            slow = {"disks": disks(psutil), "containers": containers()}
            slow_at = t
        publish({
            "t": t,
            "version": VERSION,
            "host": host,
            "os": osn,
            "kernel": platform.release(),
            "uptime": t - psutil.boot_time(),
            "cpu": round(sum(cores) / len(cores), 1),
            "cores": [round(c) for c in cores],
            "freq": freq(),
            "load": [round(x, 2) for x in os.getloadavg()],
            "ncpu": ncpu,
            "mem": {"total": vm.total, "used": vm.total - vm.available, "percent": vm.percent},
            "swap": {"total": sw.total, "used": sw.used, "percent": sw.percent},
            "temp": round(pkg) if pkg is not None else None,
            "core_temps": core_temps,
            "battery": battery(psutil),
            "net": {"rx": rx, "tx": tx},
            "io": {"read": rd, "write": wr},
            "procs": top_processes(),
            **slow,
        })
        time.sleep(max(0.0, INTERVAL - (time.time() - t)))


def publish(now):
    point = {"t": now["t"], "cpu": now["cpu"], "mem": now["mem"]["percent"], "temp": now["temp"],
             "rx": now["net"]["rx"], "tx": now["net"]["tx"]}
    with lock:
        state["now"] = now
        HISTORY.append(point)


# --------------------------------------------------------------------------- #
# Demo mode: smooth, plausible fake data. No psutil needed.
# --------------------------------------------------------------------------- #

def demo_snapshot(t, boot):
    w = lambda period, phase=0: (math.sin(t / period + phase) + 1) / 2  # noqa: E731
    cpu = 18 + 34 * w(23) * w(61, 1) + random.uniform(0, 6)
    cores = [max(1, min(100, cpu + random.uniform(-14, 22))) for _ in range(8)]
    rx = 2.5e6 * w(17, 2) ** 3 + random.uniform(2e4, 9e4)
    tx = 4.0e5 * w(29) ** 2 + random.uniform(1e4, 4e4)
    gb = 1024 ** 3
    return {
        "t": t, "version": VERSION, "host": "homelab", "os": "Ubuntu 24.04 LTS", "kernel": "6.8.0-49-generic",
        "uptime": t - boot, "cpu": round(cpu, 1), "cores": [round(c) for c in cores], "freq": 3400,
        "load": [round(cpu / 100 * 8 * 0.6, 2), 1.87, 1.52], "ncpu": 8,
        "mem": {"total": 32 * gb, "used": int((11.4 + 1.2 * w(41)) * gb), "percent": round((11.4 + 1.2 * w(41)) / 32 * 100, 1)},
        "swap": {"total": 8 * gb, "used": int(0.2 * gb), "percent": 2.5},
        "temp": round(46 + 14 * cpu / 100), "core_temps": [round(44 + 14 * c / 100) for c in cores[:4]],
        "battery": {"percent": 84.0, "plugged": True, "status": "Charging", "secsleft": None, "watts": 18.4, "health": 96},
        "net": {"rx": rx, "tx": tx},
        "io": {"read": random.uniform(0, 6e5), "write": 1.2e6 * w(13) ** 4},
        "procs": [
            {"name": "jellyfin", "cpu": round(cpu * 0.38, 1), "mem": int(1.4 * gb)},
            {"name": "postgres", "cpu": round(cpu * 0.17, 1), "mem": int(0.62 * gb)},
            {"name": "node", "cpu": round(cpu * 0.11, 1), "mem": int(0.48 * gb)},
            {"name": "dockerd", "cpu": 1.4, "mem": int(0.11 * gb)},
            {"name": "tailscaled", "cpu": 0.6, "mem": int(0.05 * gb)},
            {"name": "sshd", "cpu": 0.1, "mem": int(0.01 * gb)},
        ],
        "disks": [
            {"mount": "/", "device": "nvme0n1p2", "total": 931 * gb, "used": 412 * gb, "percent": 44.3},
            {"mount": "/boot/efi", "device": "nvme0n1p1", "total": 1 * gb, "used": int(0.08 * gb), "percent": 8.0},
            {"mount": "/srv/media", "device": "sda1", "total": 3726 * gb, "used": 3280 * gb, "percent": 88.0},
        ],
        "containers": [
            {"name": "jellyfin", "state": "running", "status": "Up 12 days", "image": "jellyfin:latest"},
            {"name": "immich-server", "state": "running", "status": "Up 12 days", "image": "immich-server:release"},
            {"name": "postgres", "state": "running", "status": "Up 12 days (healthy)", "image": "postgres:16"},
            {"name": "backup-job", "state": "exited", "status": "Exited (0) 3 hours ago", "image": "restic:latest"},
        ],
    }


def demo_sampler():
    boot = time.time() - 12 * 86400 - 4 * 3600
    t0 = time.time()
    for i in range(HISTORY.maxlen, 0, -1):  # prefill so charts are full immediately
        publish(demo_snapshot(t0 - i * INTERVAL, boot))
    while True:
        publish(demo_snapshot(time.time(), boot))
        time.sleep(INTERVAL)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

STATIC = {
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon-180.png": ("icon-180.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


def manifest(host):
    return {
        "id": "/",
        "name": f"tailpulse · {host}",
        "short_name": host[:12] or "tailpulse",
        "description": f"Live resource monitor for {host}",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#07080c",
        "theme_color": "#07080c",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "tailpulse/" + VERSION

    def log_message(self, *a):
        pass

    def _send(self, body, ctype, cache="no-store"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        with lock:
            host = state["now"].get("host") or platform.node()
        if path == "/api/now":
            with lock:
                body = json.dumps(state["now"]).encode()
            return self._send(body, "application/json")
        if path == "/api/history":
            with lock:
                body = json.dumps(list(HISTORY)).encode()
            return self._send(body, "application/json")
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB, "index.html"), encoding="utf-8") as f:
                html = f.read().replace("{{HOST}}", host.replace("<", "").replace("&", ""))
            return self._send(html.encode(), "text/html; charset=utf-8", "no-cache")
        if path == "/manifest.webmanifest":
            return self._send(json.dumps(manifest(host)).encode(), "application/manifest+json", "no-cache")
        if path in STATIC:
            name, ctype = STATIC[path]
            with open(os.path.join(WEB, name), "rb") as f:
                return self._send(f.read(), ctype, "no-cache")
        self.send_error(404)


class Server(ThreadingHTTPServer):
    daemon_threads = True


def main():
    demo = "--demo" in sys.argv
    if "--version" in sys.argv:
        print(VERSION)
        return
    if not demo:
        try:
            import psutil  # noqa: F401
        except ImportError:
            sys.exit("tailpulse: psutil is required (pip install psutil), or run with --demo")
    threading.Thread(target=demo_sampler if demo else sampler, daemon=True).start()
    print(f"tailpulse {VERSION} listening on http://{HOST}:{PORT}{' (demo data)' if demo else ''}", flush=True)
    Server((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
