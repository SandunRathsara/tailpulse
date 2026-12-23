"""Track local metrics and collect snapshots from Tailpulse peers."""
import http.client
import json
import math
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from . import metrics
else:
    import metrics

MAX_RESPONSE_BYTES = 512 * 1024
DISCOVERY_INTERVAL = 30
PROBE_RETRY = 300


def default_peers_path():
    override = os.environ.get("TAILPULSE_PEERS_FILE")
    if override:
        return Path(override).expanduser()
    if metrics.os_type() == "windows":
        directory = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
    else:
        directory = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(directory) / "tailpulse" / "peers.json"


def valid_ports(values):
    if not isinstance(values, list):
        return []
    ports = []
    for value in values:
        if type(value) is int and 1 <= value <= 65535 and value not in ports:
            ports.append(value)
    return ports


def env_ports(name, default):
    values = os.environ.get(name)
    if values is None:
        return [default]
    ports = valid_ports([int(part) for part in values.split(",") if re.fullmatch(r"[0-9]{1,5}", part.strip())])
    return ports or [default]


def load_peers_config(path):
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    out = {"auto_discover": config.get("auto_discover") is not False}
    for key, env, default in (
        ("probe_http_ports", "TAILPULSE_PROBE_HTTP_PORTS", 61210),
        ("probe_https_ports", "TAILPULSE_PROBE_HTTPS_PORTS", 8456),
    ):
        values = config.get(key)
        out[key] = valid_ports(values) if isinstance(values, list) else env_ports(env, default)
    ignore, peers = config.get("ignore"), config.get("peers")
    out["ignore"] = [value for value in ignore if isinstance(value, str)] if isinstance(ignore, list) else []
    out["peers"] = [peer for peer in peers if isinstance(peer, dict)] if isinstance(peers, list) else []
    return out


def parsed_peer_url(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https") and parts.hostname
            and parts.username is None and parts.password is None
            and not parts.query and not parts.fragment and parts.port != 0
        ):
            return parts
    except ValueError:
        pass
    return None


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def fetch_json(url, endpoint, timeout):
    parts = parsed_peer_url(url)
    if parts is None:
        return None
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = cls(parts.hostname, parts.port, timeout=timeout)
    try:
        connection.request("GET", parts.path.rstrip("/") + endpoint)
        response = connection.getresponse()
        if response.status != 200:
            return None
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) <= MAX_RESPONSE_BYTES:
            return json.loads(body, parse_constant=reject_json_constant)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None
    finally:
        connection.close()
    return None


def numeric(value):
    return type(value) in (int, float) and abs(value) <= 1e308 and math.isfinite(value)


def _valid_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return False
    host = snapshot.get("host")
    version = snapshot.get("version")
    if not isinstance(host, str) or not host.strip() or not isinstance(version, str):
        return False
    if not (numeric(snapshot.get("t")) and numeric(snapshot.get("cpu"))):
        return False
    required_objects = (
        ("mem", ("total", "used", "percent")),
        ("net", ("rx", "tx")),
        ("io", ("read", "write")),
        ("swap", ("total", "percent")),
    )
    for field, keys in required_objects:
        obj = snapshot.get(field)
        if not isinstance(obj, dict) or not all(numeric(obj.get(key)) for key in keys):
            return False
    return True


def history_point(snapshot, seen):
    memory = snapshot.get("mem")
    net = snapshot.get("net")
    values = {
        "t": snapshot.get("t"), "cpu": snapshot.get("cpu"),
        "mem": memory.get("percent") if isinstance(memory, dict) else memory,
        "temp": snapshot.get("temp"),
        "rx": net.get("rx") if isinstance(net, dict) else snapshot.get("rx"),
        "tx": net.get("tx") if isinstance(net, dict) else snapshot.get("tx"),
    }
    point = {key: value if numeric(value) else None for key, value in values.items()}
    if point["t"] is None:
        point["t"] = seen
    return point


def name_value(value):
    return value.strip() if isinstance(value, str) else ""


def alias_key(value):
    return name_value(value).rstrip(".").lower()


def tailscale_ips(peer):
    ips = peer.get("TailscaleIPs")
    return [ip for ip in ips if isinstance(ip, str)] if isinstance(ips, list) else []


class Device:
    def __init__(self, device_id, name, source, url=None):
        self.id = device_id
        self.name = name
        self.source = source
        self.url = url
        self.alias = ""
        self.tailscale_ip = None
        self.dns_name = None
        self.now = None
        self.history = deque(maxlen=metrics.HISTORY_LEN)
        self.status = "live"
        self.last_seen = None
        self.failures = 0
        self.next_poll = 0
        self.polling = False
        self.needs_history = source != "local"

    def update(self, snapshot, seen):
        self.now = snapshot
        self.name = self.alias or name_value(snapshot.get("host")) or self.name
        self.last_seen = seen
        self.status = "live"
        self.failures = 0
        self.next_poll = 0
        point = history_point(snapshot, seen)
        if self.history and self.history[-1]["t"] == point["t"]:
            self.history[-1] = point
        elif not self.history or self.history[-1]["t"] < point["t"]:
            self.history.append(point)

    def backfill(self, rows):
        if not isinstance(rows, list):
            return
        points = {point["t"]: point for point in self.history}
        for row in rows[-metrics.HISTORY_LEN:]:
            if isinstance(row, dict) and numeric(row.get("t")):
                point = history_point(row, row["t"])
                points.setdefault(point["t"], point)
        self.history.clear()
        self.history.extend(points[t] for t in sorted(points)[-metrics.HISTORY_LEN:])

    def metadata(self):
        now = self.now or {}
        os_type = now.get("os_type")
        return {
            "id": self.id, "device_id": now.get("device_id"), "name": self.name,
            "is_local": self.id == "local", "status": self.status, "last_seen": self.last_seen,
            "os_type": os_type if isinstance(os_type, str) else None, "tailscale_ip": self.tailscale_ip,
            "dns_name": self.dns_name, "source": self.source,
        }

    def payload(self):
        points = list(self.history)
        if len(points) > 60:
            points = [points[round(i * (len(points) - 1) / 59)] for i in range(60)]
        os_name = (self.now or {}).get("os")
        return {
            **self.metadata(), "os": os_name if isinstance(os_name, str) else None, "now": self.now,
            "spark": [{"t": point["t"], "cpu": point["cpu"]} for point in points],
        }


class Hub:
    def __init__(self, hub_enabled=True, demo_mode=False, sampler=None, peers_path=None):
        self._lock = threading.Lock()
        self._refresh = threading.Event()
        self._refresh_generation = 0
        self._devices = {"local": Device("local", "", "local")}
        self._negative = {}
        self._online = {}
        self._discovering = False
        self._last_scan = None
        self._tailscale_online = False
        self.hub_enabled = hub_enabled
        self.demo_mode = demo_mode
        self.sampler = sampler
        self.peers_path = peers_path
        self.self_device_id = sampler.identity["device_id"] if sampler is not None else None
        if demo_mode:
            self._seed_demo()

    def start(self):
        if self.demo_mode:
            self._start_thread(self._sample_loop)
        else:
            if self.sampler is not None:
                self._update_local(self.sampler.sample())
                self._start_thread(self._sample_loop)
            if self.hub_enabled:
                self._start_thread(self._discovery_loop)
                self._start_thread(self._poll_loop)

    @staticmethod
    def _start_thread(target):
        threading.Thread(target=target, daemon=True).start()

    def _seed_demo(self):
        now = time.time()
        self._demo_boot = now - 12 * 86400 - 4 * 3600
        self._demo_profiles = {
            "local": "linux", "wolfden": "macos",
            "wolfden-rex": "macos_desktop", "workstation": "windows",
        }
        for device_id, profile in self._demo_profiles.items():
            device = self._devices.get(device_id) or Device(device_id, device_id, "demo")
            last_seen = now - 480 if profile == "windows" else now
            for i in reversed(range(metrics.HISTORY_LEN)):
                t = last_seen - i * metrics.INTERVAL
                device.update(metrics.demo_snapshot(t, self._demo_boot, profile), t)
            if profile == "windows":
                device.status = "offline"
            self._devices[device_id] = device
        self.self_device_id = self._devices["local"].now["device_id"]

    def _update_local(self, snapshot):
        with self._lock:
            self._devices["local"].update(snapshot, snapshot["t"])

    def _sample_loop(self):
        delay = metrics.INTERVAL
        while True:
            time.sleep(delay)
            started = time.monotonic()
            if self.demo_mode:
                t = time.time()
                snapshots = {
                    device_id: metrics.demo_snapshot(t, self._demo_boot, profile)
                    for device_id, profile in self._demo_profiles.items() if profile != "windows"
                }
                with self._lock:
                    for device_id, snapshot in snapshots.items():
                        self._devices[device_id].update(snapshot, t)
            else:
                try:
                    self._update_local(self.sampler.sample())
                except Exception:
                    metrics.log_exception("sampling")
            delay = max(0, metrics.INTERVAL - (time.monotonic() - started))

    def get_local_now(self):
        with self._lock:
            return self._devices["local"].now or {}

    def get_local_history(self):
        return self.get_device_history("local")

    def get_devices_payload(self):
        with self._lock:
            local = self._devices["local"]
            peers = sorted(
                (device for device in self._devices.values() if device.id != "local"),
                key=lambda device: (device.status == "offline", device.name.lower()),
            )
            return {
                "hub": {
                    "id": "local", "device_id": self.self_device_id, "host": local.name,
                    "version": metrics.VERSION, "hub_enabled": self.hub_enabled,
                    "tailscale_online": self._tailscale_online, "discovering": self._discovering,
                    "last_scan": self._last_scan,
                },
                "devices": [device.payload() for device in [local] + peers],
            }

    def get_device_now(self, device_id):
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return None
            return {**(device.now or {}), "_device": device.metadata()}

    def get_device_history(self, device_id):
        with self._lock:
            device = self._devices.get(device_id)
            return list(device.history) if device is not None else None

    def trigger_refresh(self):
        if self.hub_enabled and not self.demo_mode:
            with self._lock:
                self._negative.clear()
                self._refresh_generation += 1
                self._refresh.set()

    def _discovery_loop(self):
        while True:
            with self._lock:
                self._refresh.clear()
                generation = self._refresh_generation
                self._discovering = True
            started = time.monotonic()
            try:
                self._discover(generation)
            except Exception:
                metrics.log_exception("discovery")
            finally:
                with self._lock:
                    self._discovering = False
                    self._last_scan = time.time()
            self._refresh.wait(max(0, DISCOVERY_INTERVAL - (time.monotonic() - started)))

    def _fetch_now(self, url, timeout):
        snapshot = fetch_json(url, "/api/now", timeout)
        if (
            _valid_snapshot(snapshot)
            and (self.self_device_id is None or snapshot.get("device_id") != self.self_device_id)
        ):
            return snapshot
        return None

    def _probe(self, urls):
        for url in urls:
            snapshot = self._fetch_now(url, 1.5)
            if snapshot is not None:
                return url, snapshot
        return None, None

    def _discover(self, generation):
        config = load_peers_config(self.peers_path or default_peers_path())
        status = metrics.read_tailscale_status()
        own = (status or {}).get("Self")
        if not isinstance(own, dict):
            own = {}
        own_ips = set(tailscale_ips(own))
        own_dns = alias_key(own.get("DNSName"))
        with self._lock:
            local = self._devices["local"]
            local.tailscale_ip = next((ip for ip in tailscale_ips(own) if metrics.is_tailscale_ipv4(ip)), None)
            local.dns_name = own_dns or None
            self._tailscale_online = (status or {}).get("BackendState", "Running" if own.get("Online") else "") == "Running"

        candidates = {}
        raw_peers = (status or {}).get("Peer")
        ignored = {alias_key(value) for value in config["ignore"]}
        if config["auto_discover"] and isinstance(raw_peers, dict):
            for key, entry in sorted(raw_peers.items()):
                if not isinstance(entry, dict):
                    continue
                host = name_value(entry.get("HostName"))
                dns = name_value(entry.get("DNSName")).rstrip(".").lower()
                ips = tailscale_ips(entry)
                tags = entry.get("Tags")
                if (
                    entry == own or (dns and dns == own_dns) or own_ips.intersection(ips)
                    or key == own.get("PublicKey")
                    or (own.get("ID") and entry.get("ID") == own["ID"])
                    or alias_key(entry.get("OS")) in ("", "ios", "android")
                    or host.lower() == "funnel-ingress-node"
                    or (isinstance(tags, list) and "tag:ingress" in tags)
                    or ignored.intersection(alias_key(value) for value in [host, dns] + ips if value)
                ):
                    continue
                ip = next((ip for ip in ips if metrics.is_tailscale_ipv4(ip)), None)
                name = host or dns or ip or key
                device_id = name if name != "local" and name not in candidates else key
                if device_id == "local" or device_id in candidates:
                    continue
                urls = [f"http://{ip}:{port}" for port in config["probe_http_ports"]] if ip else []
                if re.fullmatch(r"[a-z0-9.-]+", dns):
                    urls.extend(f"https://{dns}:{port}" for port in config["probe_https_ports"])
                candidates[device_id] = {
                    "name": name, "alias": "", "ip": ip, "dns": dns or None, "source": "discovered",
                    "urls": urls, "online": entry.get("Online") is True, "key": key,
                    "aliases": {alias_key(value) for value in [device_id, key, entry.get("ID"), host, dns] if value},
                }

        for manual in config["peers"]:
            device_id = name_value(manual.get("id"))
            if not device_id or device_id == "local":
                continue
            alias = name_value(manual.get("name"))
            matched = next(
                (key for key, peer in candidates.items() if alias_key(device_id) in peer["aliases"]), None,
            )
            url = name_value(manual.get("url")).rstrip("/")
            if not url:
                if matched and alias:
                    candidates[matched]["alias"] = alias
                continue
            parts = parsed_peer_url(url)
            if parts is None:
                continue
            peer = candidates.pop(matched, {})
            ip, dns = peer.get("ip"), peer.get("dns")
            if metrics.is_tailscale_ipv4(parts.hostname):
                ip = parts.hostname
            elif parts.hostname.endswith(".ts.net"):
                dns = parts.hostname
            candidates[device_id] = {
                "name": peer.get("name") or device_id, "alias": alias, "ip": ip, "dns": dns,
                "source": "manual", "urls": [url], "aliases": {alias_key(device_id)},
            }

        pending = {}
        now = time.monotonic()
        with self._lock:
            if config["auto_discover"] and not isinstance(raw_peers, dict):
                # A failed status command doesn't invalidate already confirmed peers.
                keep = {
                    key for key, device in self._devices.items()
                    if device.source == "discovered" and not ignored.intersection(
                        alias_key(value) for value in (key, device.name, device.dns_name, device.tailscale_ip) if value
                    )
                }
            else:
                keep = set()
            for key in list(self._devices):
                if key != "local" and key not in candidates and key not in keep:
                    del self._devices[key]
            for key, peer in candidates.items():
                device = self._devices.get(key)
                if peer["source"] == "manual":
                    self._configure_peer(key, peer, peer["urls"][0])
                    continue
                stable_key = peer["key"]
                online = peer["online"]
                if online and self._online.get(stable_key) is False:
                    self._negative.pop(stable_key, None)
                    if device:
                        device.next_poll = 0
                self._online[stable_key] = online
                if device and device.source == "discovered" and (
                    device.url in peer["urls"] or not online
                ):
                    self._configure_peer(key, peer, device.url)
                    continue
                if device and device.source == "manual":
                    del self._devices[key]
                if online and peer["urls"] and now - self._negative.get(stable_key, -math.inf) >= PROBE_RETRY:
                    pending[key] = peer

        if pending:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(self._probe, peer["urls"]): key for key, peer in pending.items()}
                for future in as_completed(futures):
                    key = futures[future]
                    url, snapshot = future.result()
                    peer = pending[key]
                    with self._lock:
                        if snapshot is not None:
                            self._configure_peer(key, peer, url).update(snapshot, time.time())
                            self._negative.pop(peer["key"], None)
                        elif self._refresh_generation == generation:
                            self._negative[peer["key"]] = time.monotonic()

    def _configure_peer(self, key, peer, url):
        device = self._devices.get(key)
        if device is None or device.url != url:
            device = Device(key, peer["name"], peer["source"], url)
            self._devices[key] = device
        device.alias = peer["alias"]
        device.name = device.alias or name_value((device.now or {}).get("host")) or peer["name"]
        device.source = peer["source"]
        device.tailscale_ip = peer["ip"]
        device.dns_name = peer["dns"]
        return device

    def _poll_loop(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            while True:
                now = time.monotonic()
                with self._lock:
                    due = [
                        peer for peer in self._devices.values()
                        if peer.url and not peer.polling and peer.next_poll <= now
                    ]
                    for peer in due:
                        peer.polling = True
                for peer in due:
                    try:
                        pool.submit(self._poll_peer, peer)
                    except RuntimeError:  # The system can refuse to start a thread.
                        with self._lock:
                            peer.polling = False
                        metrics.log_exception("polling")
                time.sleep(metrics.INTERVAL)

    def _poll_peer(self, peer):
        try:
            snapshot = self._fetch_now(peer.url, 2.5)
            seen = time.time()
            if (peer.needs_history and peer.now is not None) or (
                snapshot is not None and (peer.needs_history or peer.status == "offline")
            ):
                rows = fetch_json(peer.url, "/api/history", 2.5)
                with self._lock:
                    peer.backfill(rows)
                    peer.needs_history = False
            if snapshot is None:
                with self._lock:
                    peer.failures += 1
                    if peer.failures >= 4:
                        peer.status = "offline"
                        peer.next_poll = time.monotonic() + (15 if peer.failures == 4 else 30)
                    elif peer.failures >= 2:
                        peer.status = "stale"
                return
            with self._lock:
                peer.update(snapshot, seen)
        finally:
            with self._lock:
                peer.polling = False
