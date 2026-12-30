#!/usr/bin/env python3
"""Serve the Tailpulse monitor, JSON API, and verified self-updates."""
import argparse
import ipaddress
import json
import os
import platform
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

if __package__:
    from . import metrics
    from .hub import Hub
else:
    import metrics
    from hub import Hub

VERSION = metrics.VERSION
HOST = os.environ.get("TAILPULSE_HOST", "127.0.0.1")
PORT = os.environ.get("TAILPULSE_PORT", "61210")
WEB = Path(__file__).resolve().parent / "web"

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

    def log_message(self, *args):
        pass

    def _send(self, body, ctype, cache="no-store", status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=200):
        return self._send(json.dumps(data).encode(), "application/json", status=status)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        hub = self.server.hub
        if path == "/api/now":
            return self._json(hub.get_local_now())
        if path == "/api/history":
            return self._json(hub.get_local_history())
        if path == "/api/devices":
            if "1" in parse_qs(query).get("refresh", []):
                hub.trigger_refresh()
            return self._json(hub.get_devices_payload())
        if path == "/api/update":
            if "1" in parse_qs(query).get("refresh", []):
                return self._json(hub.updater.check_now(force=False, min_interval=30.0))
            return self._json(hub.updater.status())
        if path.startswith("/api/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[2] == "devices":
                device_id = unquote(parts[3])
                if parts[4] == "now":
                    data = hub.get_device_now(device_id)
                elif parts[4] == "history":
                    data = hub.get_device_history(device_id)
                else:
                    data = None
                if data is not None:
                    return self._json(data)
            return self._json({"error": "Not found"}, 404)
        host = hub.get_local_now().get("host") or platform.node()
        if path in ("/", "/index.html"):
            html = (WEB / "index.html").read_text(encoding="utf-8")
            html = html.replace("{{HOST}}", host.replace("<", "").replace("&", ""))
            return self._send(html.encode(), "text/html; charset=utf-8", "no-cache")
        if path == "/manifest.webmanifest":
            return self._send(json.dumps(manifest(host)).encode(), "application/manifest+json", "no-cache")
        if path in STATIC:
            name, ctype = STATIC[path]
            try:
                body = (WEB / name).read_bytes()
            except FileNotFoundError:
                self.send_error(404)
            else:
                return self._send(body, ctype, "no-cache")
        else:
            self.send_error(404)

    def _check_csrf(self):
        if self.headers.get("X-Tailpulse-Action", "").strip() != "update":
            self._json({"error": "Missing or invalid X-Tailpulse-Action header"}, 403)
            return False
        host = self.headers.get("Host", "").strip().lower()
        origin = self.headers.get("Origin")
        if origin is not None:
            if not host or urlsplit(origin).netloc.lower() != host:
                self._json({"error": "Cross-origin request blocked"}, 403)
                return False
        else:
            referer = self.headers.get("Referer")
            if referer is not None:
                if not host or urlsplit(referer).netloc.lower() != host:
                    self._json({"error": "Cross-origin request blocked"}, 403)
                    return False
        return True

    def do_POST(self):
        length_header = self.headers.get("Content-Length")
        if length_header is not None:
            try:
                length = int(length_header)
            except (TypeError, ValueError):
                self._json({"error": "Invalid Content-Length"}, 400)
                return
            if length < 0 or length > 65536:
                self._json({"error": "Request body too large"}, 413)
                return
            self.rfile.read(length)
        path, _, _ = self.path.partition("?")
        hub = self.server.hub
        if path == "/api/update":
            if not self._check_csrf():
                return
            status, data = hub.updater.start_update()
            return self._json(data, status)
        if path == "/api/update/all":
            if not self._check_csrf():
                return
            status, data = hub.trigger_fleet_update()
            return self._json(data, status)
        if path.startswith("/api/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[2] == "devices" and parts[4] == "update":
                if not self._check_csrf():
                    return
                status, data = hub.trigger_peer_update(unquote(parts[3]))
                return self._json(data, status)
        return self._json({"error": "Not found"}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, hub):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        address = socket.getaddrinfo(*address, family=self.address_family, type=self.socket_type)[0][4]
        ip = ipaddress.ip_address(address[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if ip.is_unspecified or (mapped is not None and mapped.is_unspecified):
            raise OSError("tailpulse requires a specific listen address")
        self.hub = hub
        super().__init__(address, handler)


def start_listener(ip, primary):
    try:
        listener = Server((ip, primary.server_port), Handler, primary.hub)
    except OSError:
        return None  # Tailscale may report the address before it's ready to bind.
    listener.thread = threading.Thread(target=listener.serve_forever, daemon=True)
    try:
        listener.thread.start()
    except RuntimeError:  # The system can refuse to start a thread.
        listener.server_close()
        raise
    return listener


def watch_tailscale_listener(primary, stop):
    listener = None
    try:
        while not stop.is_set():
            try:
                ip = metrics.detect_tailscale_ipv4()
                # A lookup can fail on a busy machine, so only a new address replaces the listener.
                if metrics.is_tailscale_ipv4(ip) and not stop.is_set():
                    if listener is not None and (
                        listener.server_address[0] != ip or not listener.thread.is_alive()
                    ):
                        listener.shutdown()
                        listener.server_close()
                        listener = None
                    if listener is None:
                        listener = start_listener(ip, primary)
            except Exception:
                metrics.log_exception("Tailscale listener")
            stop.wait(5)
    finally:
        if listener is not None:
            listener.shutdown()
            listener.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--demo", action="store_true")
    hub_flags = parser.add_mutually_exclusive_group()
    hub_flags.add_argument("--hub", dest="hub_enabled", action="store_true")
    hub_flags.add_argument("--no-hub", dest="hub_enabled", action="store_false")
    parser.set_defaults(hub_enabled=os.environ.get("TAILPULSE_HUB", "1") != "0")
    parser.add_argument(
        "--bind-tailscale", action="store_true", default=os.environ.get("TAILPULSE_BIND") == "tailscale",
    )
    args = parser.parse_args()

    sampler = None
    if not args.demo:
        try:
            import psutil
        except ImportError:
            parser.exit(1, "tailpulse: psutil is required (pip install psutil), or run with --demo\n")
        sampler = metrics.LocalSampler(psutil)
    hub = Hub(hub_enabled=args.hub_enabled, demo_mode=args.demo, sampler=sampler)
    with Server((HOST, int(PORT)), Handler, hub) as primary:
        hub.start()
        stop = threading.Event()
        watcher = None
        if args.bind_tailscale and HOST in ("127.0.0.1", "::1", "localhost"):
            watcher = threading.Thread(target=watch_tailscale_listener, args=(primary, stop), daemon=True)
            watcher.start()
        display_host = f"[{HOST}]" if ":" in HOST else HOST
        demo = " (demo data)" if args.demo else ""
        print(f"tailpulse {VERSION} listening on http://{display_host}:{primary.server_port}{demo}", flush=True)
        try:
            primary.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            if watcher is not None:
                watcher.join()


if __name__ == "__main__":
    main()
