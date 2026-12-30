"""Exercise platform metrics, peer collection, and the HTTP API."""
import contextlib
import http.client
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from app import hub, metrics, server


def partition(device, mount, fstype, opts="rw"):
    return SimpleNamespace(device=device, mountpoint=mount, fstype=fstype, opts=opts)


class FakeUpdater:
    def __init__(self, status=None, start_result=None):
        self.status_payload = {
            "current_version": "1.0.2", "latest_version": "1.1.0", "latest_tag": "v1.1.0",
            "release_url": None, "published_at": None, "notes": None,
            "update_available": True, "state": "idle", "error": None, "checked_at": None,
            "check_enabled": True, "web_update_enabled": True, "can_self_update": True,
            "self_update_reason": None, "target_version": None, "started_at": None,
        }
        if status:
            self.status_payload.update(status)
        self.start_result = start_result or (202, {"state": "downloading", "target_version": "1.1.0"})
        self.calls = []
        self.check_result = None

    def status(self):
        return dict(self.status_payload)

    def start(self):
        self.calls.append(("start",))

    def check_now(self, force=False, min_interval=0.0):
        self.calls.append(("check_now", force, min_interval))
        if self.check_result is not None:
            self.status_payload.update(self.check_result)
        return self.status()

    def start_update(self):
        self.calls.append(("start_update",))
        return self.start_result


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.psutil = Mock()
        self.psutil.disk_usage.return_value = SimpleNamespace(total=100, used=30, percent=30)
        platform_system = patch.object(metrics.platform, "system", return_value="Linux")
        self.system = platform_system.start()
        self.addCleanup(platform_system.stop)

    def test_linux_temperatures(self):
        cases = (
            ("coretemp", [("Package id 0", 62.5), ("Core 0", 55.6), ("Core 1", None)], (62.5, [56])),
            ("k10temp", [("Tctl", 65.5), ("Tccd1", 52.2), ("Tccd2", float("nan"))], (65.5, [52])),
            ("zenpower", [("Tdie", 58.5), ("Tccd1", 50.7)], (58.5, [51])),
            ("cpu_thermal", [("", 45.2)], (45.2, [])),
        )
        for driver, reading, expected in cases:
            with self.subTest(driver=driver):
                self.psutil.sensors_temperatures.return_value = {
                    driver: [SimpleNamespace(label=label, current=value) for label, value in reading],
                }
                self.assertEqual(metrics.temperatures(self.psutil), expected)

    def test_linux_battery_power_and_health(self):
        self.psutil.sensors_battery.return_value = SimpleNamespace(
            percent=73.25, power_plugged=False, secsleft=3600,
        )
        cases = (
            ({"power_now": "12500000", "charge_full": "3600", "charge_full_design": "4000"}, 12.5, 90),
            ({
                "current_now": "1500000", "voltage_now": "12000000",
                "energy_full": "4000", "energy_full_design": "5000",
            }, 18.0, 80),
        )
        for fields, watts, health in cases:
            with self.subTest(fields=fields), patch.object(
                metrics.glob, "glob", return_value=["/sys/class/power_supply/BAT0/"],
            ) as find_battery, patch.object(
                metrics, "read_sys", side_effect=lambda path: fields.get(path.name),
            ):
                fields["status"] = "Discharging"
                self.assertEqual(metrics.battery(self.psutil), {
                    "percent": 73.2, "plugged": False, "status": "Discharging",
                    "secsleft": 3600, "watts": watts, "health": health,
                })
                find_battery.assert_called_once_with("/sys/class/power_supply/BAT*/")

    def test_unknown_battery_power_source(self):
        cases = (
            ("adapter online", "Linux", {"ADP1": "1", "usb": "0"}, True),
            ("online 2", "Linux", {"ADP1": "0", "usb": "2"}, True),
            ("all offline", "Linux", {"ADP1": "0", "usb": "0"}, False),
            ("unreadable", "Linux", {"ADP1": None}, None),
            ("macOS", "Darwin", {"ADP1": "1"}, None),
            ("Windows", "Windows", {"ADP1": "1"}, None),
        )
        self.psutil.sensors_battery.return_value = SimpleNamespace(percent=80, power_plugged=None, secsleft=-1)
        for name, system, adapters, plugged in cases:
            files = {("BAT0", "type"): "Battery", ("BAT0", "online"): "1", ("BAT0", "status"): "Not charging"}
            for adapter, online in adapters.items():
                files.update({(adapter, "type"): "Mains", (adapter, "online"): online})
            self.system.return_value = system
            with self.subTest(name), patch.object(
                metrics.glob, "glob", side_effect=lambda pattern: [
                    "/sys/class/power_supply/" + entry + "/"
                    for entry in (["BAT0"] if "BAT" in pattern else ["BAT0", *adapters])
                ],
            ), patch.object(
                metrics, "read_sys", side_effect=lambda path: files.get((path.parent.name, path.name)),
            ), patch.object(metrics, "command_output", return_value=""):
                self.assertIs(metrics.battery(self.psutil)["plugged"], plugged)

    def test_linux_disks_filter_virtual_and_system_mounts(self):
        self.psutil.disk_partitions.return_value = [
            partition("/dev/sdb1", "/media/data", "ext4"),
            partition("/dev/sda1", "/", "ext4"),
            partition("/dev/loop0", "/opt/squashed", "squashfs"),
            partition("overlay", "/opt/overlay", "overlay"),
            partition("tmpfs", "/opt/memory", "tmpfs"),
        ] + [
            partition("/dev/sdc" + str(index), mount, "ext4")
            for index, mount in enumerate(("/var/lib/data", "/snap/foo", "/run/foo", "/proc", "/sys"))
        ]
        self.assertEqual([disk["mount"] for disk in metrics.disks(self.psutil)], ["/", "/media/data"])
        self.psutil.disk_partitions.assert_called_once_with(all=False)

    def test_network_counters_filter_virtual_interfaces(self):
        cases = (
            ("Linux", "enp3s0", "wlan0", ("lo", "docker0", "veth12", "br-test", "tailscale0", "wg0")),
            ("Darwin", "en0", "en1", ("lo0", "utun0", "awdl0", "bridge0")),
            ("Windows", "Wi-Fi", "Ethernet", ("Tailscale Tunnel", "vEthernet (WSL)", "Software Loopback")),
        )
        for system, wired, wireless, virtual in cases:
            with self.subTest(system=system):
                self.system.return_value = system
                self.psutil.net_io_counters.return_value = {
                    wired: SimpleNamespace(bytes_recv=100, bytes_sent=20),
                    wireless: SimpleNamespace(bytes_recv=30, bytes_sent=50),
                    **{nic: SimpleNamespace(bytes_recv=10000, bytes_sent=20000) for nic in virtual},
                }
                self.assertEqual(metrics.net_bytes(self.psutil), (130, 70))

    def test_linux_os_release_fallback(self):
        with patch.object(metrics, "platform", SimpleNamespace(system=lambda: "Linux")), patch.object(
            metrics, "read_sys", return_value='NAME=Example\nPRETTY_NAME="Example Linux 22.04"\n',
        ) as read_sys:
            self.assertEqual(metrics.os_name(), "Example Linux 22.04")
        read_sys.assert_called_once_with("/etc/os-release")

    def test_macos_ioreg_battery(self):
        self.system.return_value = "Darwin"
        self.psutil.sensors_battery.return_value = SimpleNamespace(
            percent=80, power_plugged=True, secsleft=-1,
        )
        for amps, external, charging, status in (
            (2 ** 64 - 1500, "No", "No", "Discharging"),
            (1500, "Yes", "Yes", "Charging"),
            (0, "Yes", "No", "Full"),
        ):
            output = f"""
                "Amperage" = {amps}
                "Voltage" = 12000
                "DesignCapacity" = 5000
                "AppleRawMaxCapacity" = 4500
                "MaxCapacity" = 100
                "ExternalConnected" = {external}
                "IsCharging" = {charging}
            """
            with self.subTest(status=status), patch.object(metrics, "command_output", return_value=output) as cmd:
                self.assertEqual(metrics.battery(self.psutil), {
                    "percent": 80, "plugged": external == "Yes", "status": status,
                    "secsleft": None, "watts": 0.0 if amps == 0 else 18.0, "health": 90,
                })
                cmd.assert_called_once_with(["ioreg", "-rc", "AppleSmartBattery"], 1)

    def test_macos_disks_keep_root_and_external_volumes(self):
        self.system.return_value = "Darwin"
        self.psutil.disk_partitions.return_value = [
            partition("/dev/disk3s5", "/System/Volumes/Data", "apfs"),
            partition("/dev/disk3s2", "/System/Volumes/Preboot", "apfs"),
            partition("/dev/disk9s1", "/Volumes/Backup", "apfs"),
            partition("/dev/disk3s1", "/", "apfs"),
            partition("/dev/disk9s1", "/Volumes/Backup/duplicate", "apfs"),
        ]
        self.assertEqual([disk["mount"] for disk in metrics.disks(self.psutil)], ["/", "/Volumes/Backup"])

    def test_macos_null_cpu_frequency(self):
        self.system.return_value = "Darwin"
        self.psutil.cpu_freq.return_value = None
        self.assertIsNone(metrics.cpu_freq(self.psutil))
        self.psutil.cpu_freq.assert_called_once_with()

    def test_macos_temperatures(self):
        self.system.return_value = "Darwin"
        tier1 = [
            ("gas gauge battery", 33.0),
            ("NAND CH0 temp", 38.0),
            ("PMU tdev1", 39.0),
            ("GPU MTR Temp Sensor1", 52.0),
            ("SOC MTR Temp Sensor0", 49.0),
            ("PMU tdie1", 54.4),
            ("PMU tdie2", 57.6),
        ]
        self.assertEqual(metrics.macos_temperatures(lambda: tier1), (56.0, [54, 58]))

        tier2 = [
            ("gas gauge battery", 31.0),
            ("pACC MTR Temp Sensor0", 61.2),
            ("eACC MTR Temp Sensor0", 48.8),
            ("SOC MTR Temp Sensor0", 44.0),
        ]
        self.assertEqual(metrics.macos_temperatures(lambda: tier2), (55.0, [61, 49]))

        tier3 = [("PMGR SOC Die Temp Sensor0", 46.5), ("PMU tdev2", 35.0)]
        self.assertEqual(metrics.macos_temperatures(lambda: tier3), (46.5, []))

        invalid = [("PMU tdie1", float("nan")), ("PMU tdie2", 0), ("PMU tdie3", 150), ("battery", 40.0)]
        self.assertEqual(metrics.macos_temperatures(lambda: invalid), (None, []))
        self.assertEqual(metrics.macos_temperatures(Mock(side_effect=RuntimeError("boom"))), (None, []))

        with patch.object(metrics, "macos_temperatures", return_value=(52.0, [51, 53])) as reader:
            self.assertEqual(metrics.temperatures(self.psutil), (52.0, [51, 53]))
        reader.assert_called_once_with()

    def test_macos_docker_socket_locations(self):
        self.system.return_value = "Darwin"
        sockets = (
            "~/.docker/run/docker.sock", "~/.orbstack/run/docker.sock", "~/.colima/default/docker.sock",
        )
        payload = [{"Names": ["/web"], "State": "running", "Status": "Up", "Image": "example/nginx:alpine"}]
        for socket in sockets:
            with self.subTest(socket=socket):
                target = Path(socket).expanduser()
                with patch.dict(metrics.os.environ, {"TAILPULSE_DOCKER_SOCK": ""}), patch.object(
                    Path, "is_socket", autospec=True, side_effect=lambda path: path == target,
                ), patch.object(metrics, "UnixHTTP") as http:
                    client = http.return_value
                    client.getresponse.return_value = SimpleNamespace(
                        status=200, read=lambda: json.dumps(payload).encode(),
                    )
                    self.assertEqual(metrics.containers(), [
                        {"name": "web", "state": "running", "status": "Up", "image": "nginx:alpine"},
                    ])
                    self.assertEqual(http.call_args, call(str(target)))
                    client.request.assert_called_once_with("GET", "/containers/json?all=1")

    def set_processes(self, *rows, end=None):
        """Fake psutil.process_iter(), which reads attributes inside its generator."""
        def process(pid, name, cpu):
            info = {"name": name, "cpu_percent": cpu, "memory_info": SimpleNamespace(rss=8192)}
            # An exception in place of the name is raised when the process is read.
            return SimpleNamespace(pid=pid, as_dict=Mock(
                side_effect=name if isinstance(name, Exception) else None, return_value=info,
            ))

        def process_iter(attrs=None):
            for row in rows:
                item = process(*row)
                if attrs is not None:
                    item.info = item.as_dict(attrs)
                yield item
            if end is not None:
                raise end

        self.psutil.NoSuchProcess = self.psutil.AccessDenied = RuntimeError
        self.psutil.process_iter = process_iter

    def test_top_processes_survive_psutil_system_error(self):
        first, last = ({"name": name, "cpu": cpu, "mem": 8192} for name, cpu in (("first", 30), ("last", 20)))
        with self.subTest("one process"):
            self.set_processes((1, "first", 30), (2, SystemError("proc_cmdline"), 0), (3, "last", 20))
            self.assertEqual(metrics.top_processes(self.psutil, ncpu=1), [first, last])
        with self.subTest("iteration"):
            self.set_processes((1, "first", 30), end=SystemError("pids"))
            self.assertEqual(metrics.top_processes(self.psutil, ncpu=1), [first])

    def test_windows_top_processes_omit_idle(self):
        self.system.return_value = "Windows"
        self.set_processes((0, "Idle", 400), (9, "System Idle Process", 350), (10, "browser.exe", 80))
        self.assertEqual(metrics.top_processes(self.psutil, ncpu=4), [
            {"name": "browser.exe", "cpu": 20.0, "mem": 8192},
        ])

    def test_windows_load_avg_unavailable(self):
        self.system.return_value = "Windows"
        with patch.object(metrics, "os", SimpleNamespace()):
            self.assertIsNone(metrics.load_avg(SimpleNamespace()))
            self.assertIsNone(metrics.load_avg(Mock(getloadavg=Mock(side_effect=NotImplementedError))))

    def test_windows_disks_skip_optical_and_unready_drives(self):
        self.system.return_value = "Windows"
        self.psutil.disk_partitions.return_value = [
            partition("D:", "D:\\", "UDF", "ro,CDROM"),
            partition("E:", "E:\\", ""),
            partition("F:", "F:\\", "NTFS"),
            partition("C:", "C:\\", "NTFS"),
        ]

        def disk_usage(mount):
            if mount == "F:\\":
                raise OSError("Device not ready")
            return SimpleNamespace(total=100, used=30, percent=30)

        self.psutil.disk_usage.side_effect = disk_usage
        with patch.dict(metrics.os.environ, {"SystemDrive": "C:"}):
            self.assertEqual([disk["mount"] for disk in metrics.disks(self.psutil)], ["C:\\"])
        self.assertEqual(self.psutil.disk_usage.call_args_list, [call("F:\\"), call("C:\\")])

    def test_windows_docker_json_lines_and_timeout(self):
        self.system.return_value = "Windows"
        rows = [
            {"Names": "web", "State": "running", "Status": "Up", "Image": "nginx:alpine"},
            {"Names": "job", "State": "exited", "Status": "Exited (0)", "Image": "busybox"},
        ]
        command = ["docker.exe", "ps", "-a", "--format", "{{json .}}"]
        with patch.object(metrics.shutil, "which", return_value="docker.exe"), patch.object(
            metrics.subprocess, "check_output",
            side_effect=["\n\n".join(map(json.dumps, rows)), subprocess.TimeoutExpired(command, 2)],
        ) as check_output:
            self.assertEqual(metrics.containers(), [
                {"name": "web", "state": "running", "status": "Up", "image": "nginx:alpine"},
                {"name": "job", "state": "exited", "status": "Exited (0)", "image": "busybox"},
            ])
            check_output.assert_called_once_with(
                command, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=2,
                **metrics._subprocess_kwargs(),
            )
            self.assertIsNone(metrics.containers())

    def test_tailscale_ipv4_range(self):
        for address in ("100.64.0.1", "100.127.255.254"):
            with self.subTest(address=address):
                self.assertTrue(metrics.is_tailscale_ipv4(address))
        for address in ("192.168.1.5", "0.0.0.0", "127.0.0.1", "100.63.255.255", "100.128.0.0", "", "nope", "100.64.0.256"):
            with self.subTest(address=address):
                self.assertFalse(metrics.is_tailscale_ipv4(address))

    def test_detect_tailscale_ipv4_requires_tailscale_interface(self):
        addrs = {
            "eth0": [SimpleNamespace(family=socket.AF_INET, address="100.64.0.10")],
            "tailscale0": [SimpleNamespace(family=socket.AF_INET, address="100.64.0.20")],
        }
        fake_psutil = SimpleNamespace(net_if_addrs=lambda: addrs)
        with patch.dict(sys.modules, {"psutil": fake_psutil}):
            # When the tailscale CLI exists and reports no address, never fall back to eth0/other interfaces.
            with patch.object(metrics, "find_tailscale_bin", return_value="tailscale"), patch.object(
                metrics, "command_output", return_value="",
            ):
                self.assertIsNone(metrics.detect_tailscale_ipv4())

            # When the CLI is missing, allow fallback ONLY on a Tailscale interface.
            with patch.object(metrics, "find_tailscale_bin", return_value=None):
                self.assertEqual(metrics.detect_tailscale_ipv4(), "100.64.0.20")
                addrs.pop("tailscale0")
                self.assertIsNone(metrics.detect_tailscale_ipv4())

    def test_windows_subprocess_hides_console_window(self):
        fake_os = SimpleNamespace(name="nt")
        with patch.object(metrics, "os", fake_os), patch.object(
            metrics.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True,
        ), patch.object(metrics.subprocess, "check_output", return_value="ok\n") as check_output:
            self.assertEqual(metrics.command_output(["tailscale", "ip", "-4"], 2), "ok")
        check_output.assert_called_once_with(
            ["tailscale", "ip", "-4"], stderr=subprocess.DEVNULL, encoding="utf-8",
            errors="replace", timeout=2, creationflags=0x08000000,
        )


def serve(listener, add_cleanup):
    worker = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    add_cleanup(listener.server_close)
    add_cleanup(worker.join, 3)
    add_cleanup(listener.shutdown)
    return listener


class MockPeerHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        self._respond()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.server.post_requests.append((self.path, dict(self.headers)))
        self._respond()

    def _respond(self):
        status, body = self.server.responses.get(self.path, (404, b""))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HubTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_path = Path(directory.name) / "peers.json"
        sampler = SimpleNamespace(identity={"device_id": "hub-id"})
        self.hub = hub.Hub(sampler=sampler, peers_path=self.config_path)
        self.listener = ThreadingHTTPServer(("127.0.0.1", 0), MockPeerHandler)
        self.listener.requests = []
        self.listener.post_requests = []
        self.listener.responses = {}
        serve(self.listener, self.addCleanup)
        self.url = f"http://127.0.0.1:{self.listener.server_port}"
        self.snapshot = {
            "device_id": "peer-id", "host": "peer-host", "t": 100, "cpu": 30,
            "cores": [30], "ncpu": 1, "uptime": 1000, "os": "Linux", "kernel": "6.8",
            "mem": {"total": 1024, "used": 512, "percent": 50},
            "swap": {"total": 0, "used": 0, "percent": 0},
            "net": {"rx": 100.0, "tx": 50.0},
            "io": {"read": 0.0, "write": 0.0},
            "procs": [], "disks": [],
            "version": metrics.VERSION, "os_type": "linux",
        }
        self.set_response("/api/now", self.snapshot)
        self.set_response("/api/history", [{"t": 98, "cpu": 20}, {"t": 100, "cpu": 0}])
        self.clock = SimpleNamespace(monotonic=Mock(return_value=1000.0), time=Mock(return_value=2000.0))
        clock_patch = patch.object(hub, "time", self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        # Route synthetic tailnet IPs to the loopback server while keeping real HTTP.
        connection = http.client.HTTPConnection
        route_peers = patch.object(
            hub.http.client, "HTTPConnection",
            side_effect=lambda host, port, timeout: connection("127.0.0.1", port, timeout=timeout),
        )
        self.connect = route_peers.start()
        self.addCleanup(route_peers.stop)

    def set_response(self, path, payload, status=200):
        self.listener.responses[path] = (status, json.dumps(payload).encode())

    def configure(self, **overrides):
        config = {
            "probe_http_ports": [self.listener.server_port],
            "probe_https_ports": [],
            **overrides,
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def discover(self, status):
        self.connect.reset_mock()
        with patch.object(metrics, "find_tailscale_bin", return_value="tailscale"), patch.object(
            metrics, "command_output", return_value=json.dumps(status),
        ) as command:
            self.hub._discover(self.hub._refresh_generation)
        command.assert_called_once_with(["tailscale", "status", "--json"], 3)
        return self.connect.call_args_list

    def test_tailscale_discovery_filters_peers(self):
        self.configure(ignore=["HIDDEN.EXAMPLE.TS.NET."])
        entries = (
            ("self", "Linux", {}),
            ("desktop", "Linux", {}),
            ("phone", "iOS", {}),
            ("tablet", "android", {}),
            ("funnel-ingress-node", "Linux", {}),
            ("tagged", "Linux", {"Tags": ["tag:ingress"]}),
            ("empty", "", {"DNSName": ""}),
            ("hidden", "Linux", {}),
        )
        peers = {
            name: {
                "HostName": name, "OS": os_name, "Online": True,
                "DNSName": f"{name}.example.ts.net.", "TailscaleIPs": [f"100.64.0.{index}"],
                **extra,
            }
            for index, (name, os_name, extra) in enumerate(entries, 1)
        }
        self.assertEqual(
            self.discover({"BackendState": "Running", "Self": peers["self"], "Peer": peers}),
            [call("100.64.0.2", self.listener.server_port, timeout=1.5)],
        )
        payload = self.hub.get_devices_payload()
        self.assertTrue(payload["hub"]["tailscale_online"])
        local, remote = payload["devices"]
        self.assertEqual(local["tailscale_ip"], "100.64.0.1")
        self.assertEqual((remote["id"], remote["source"], remote["dns_name"]),
                         ("desktop", "discovered", "desktop.example.ts.net"))
        self.assertEqual(remote["now"], self.snapshot)

        self.hub._poll_peer(self.hub._devices["desktop"])
        self.assertEqual(self.listener.requests, ["/api/now", "/api/now", "/api/history"])
        self.assertEqual([point["t"] for point in self.hub.get_device_history("desktop")], [98, 100])

    def test_manual_peer_backfill_polling_and_failure_recovery(self):
        self.configure(auto_discover=False, peers=[{"id": "lab", "url": self.url, "name": "Home Lab"}])
        self.discover({})
        peer = self.hub._devices["lab"]
        self.hub._poll_peer(peer)
        self.assertEqual(self.listener.requests, ["/api/now", "/api/history"])
        now = self.hub.get_device_now("lab")
        self.assertEqual((now["host"], now["_device"]["name"], now["_device"]["source"]),
                         ("peer-host", "Home Lab", "manual"))
        self.assertEqual([(point["t"], point["cpu"]) for point in self.hub.get_device_history("lab")],
                         [(98, 20), (100, 30)])

        updated = dict(self.snapshot, t=102, cpu=40)
        self.set_response("/api/now", updated)
        self.clock.time.return_value = 2002.0
        self.hub._poll_peer(peer)
        self.assertEqual(self.listener.requests, ["/api/now", "/api/history", "/api/now"])
        self.assertEqual(self.hub.get_device_history("lab")[-1]["cpu"], 40)

        self.set_response("/api/now", None, status=503)
        for miss, status, backoff in (
            (1, "live", 0), (2, "stale", 0), (3, "stale", 0), (4, "offline", 15), (5, "offline", 30),
        ):
            with self.subTest(miss=miss):
                tick = max(self.clock.monotonic.return_value + 2, peer.next_poll)
                self.clock.monotonic.return_value = tick
                self.clock.time.return_value = 2002.0 + miss * 10
                self.hub._poll_peer(peer)
                latest = self.hub.get_devices_payload()["devices"][1]
                self.assertEqual(latest["status"], status)
                self.assertEqual(latest["now"], updated)
                self.assertEqual(latest["last_seen"], 2002.0)
                self.assertEqual(peer.next_poll, tick + backoff if backoff else 0)
        self.assertEqual(self.listener.requests.count("/api/history"), 1)

        self.clock.monotonic.return_value = peer.next_poll
        self.set_response("/api/now", dict(updated, t=106))
        self.set_response("/api/history", [{"t": 104, "cpu": 35}])
        self.hub._poll_peer(peer)
        self.assertEqual(self.hub.get_device_now("lab")["_device"]["status"], "live")
        self.assertEqual((peer.failures, peer.next_poll), (0, 0))
        self.assertEqual([point["t"] for point in self.hub.get_device_history("lab")], [98, 100, 102, 104, 106])

    def run_loop(self, loop, passes):
        """Run a hub loop for a number of passes and return what it logged."""
        class Done(BaseException):
            pass

        self.clock.sleep = Mock(side_effect=[None] * passes + [Done])
        stderr = io.StringIO()
        with patch.dict(metrics._logged, clear=True), contextlib.redirect_stderr(stderr):
            self.assertRaises(Done, loop)
        return stderr.getvalue()

    def test_logging_survives_a_failed_write(self):
        with patch.dict(metrics._logged, clear=True), patch.object(
            metrics.sys, "stderr", Mock(write=Mock(side_effect=OSError("disk full"))),
        ):
            metrics.log_exception("test")

    def test_sampling_continues_after_exceptions(self):
        self.hub.sampler.sample = Mock(side_effect=[
            dict(self.snapshot, t=1), SystemError("first"), ValueError("second"), dict(self.snapshot, t=4),
        ])
        log = self.run_loop(self.hub._sample_loop, 4)
        self.assertEqual([point["t"] for point in self.hub.get_local_history()], [1, 4])
        self.assertIn("SystemError: first", log)
        self.assertNotIn("second", log)

    def test_polling_and_discovery_continue_when_threads_cannot_start(self):
        self.configure(auto_discover=False, peers=[{"id": "lab", "url": self.url}])
        self.discover({})
        peer = self.hub._devices["lab"]
        with patch.object(hub.ThreadPoolExecutor, "submit", side_effect=RuntimeError("can't start new thread")):
            log = self.run_loop(self.hub._poll_loop, 2)
        self.assertIn("can't start new thread", log)
        self.assertFalse(peer.polling)

        self.hub._refresh.wait = lambda timeout: self.clock.sleep(timeout)
        with patch.object(self.hub, "_discover", side_effect=RuntimeError("can't start new thread")) as discover:
            log = self.run_loop(self.hub._discovery_loop, 2)
        self.assertIn("can't start new thread", log)
        self.assertEqual(discover.call_count, 3)

    def test_negative_probe_cache_expires_and_refresh_clears_it(self):
        self.configure()
        status = {"Peer": {"peer-key": {
            "HostName": "desktop", "OS": "linux", "Online": True, "TailscaleIPs": ["100.64.0.2"],
        }}}
        self.set_response("/api/now", None, status=503)
        self.discover(status)
        self.assertEqual(self.listener.requests, ["/api/now"])
        self.assertIsNone(self.hub.get_device_now("desktop"))

        self.clock.monotonic.return_value += hub.PROBE_RETRY - 1
        self.discover(status)
        self.assertEqual(self.listener.requests, ["/api/now"])

        self.clock.monotonic.return_value += 1
        self.discover(status)
        self.assertEqual(self.listener.requests, ["/api/now"] * 2)

        self.set_response("/api/now", self.snapshot)
        self.discover(status)
        self.assertEqual(self.listener.requests, ["/api/now"] * 2)
        self.hub.trigger_refresh()
        self.assertTrue(self.hub._refresh.is_set())
        self.discover(status)
        self.assertEqual(self.listener.requests, ["/api/now"] * 3)
        self.assertEqual(self.hub.get_device_now("desktop")["device_id"], "peer-id")

    def test_discovery_rejects_own_device_id(self):
        self.configure()
        self.set_response("/api/now", dict(self.snapshot, device_id="hub-id"))
        self.discover({"Peer": {"loop-key": {
            "HostName": "loop", "OS": "linux", "Online": True, "TailscaleIPs": ["100.64.0.2"],
        }}})
        self.assertEqual(self.listener.requests, ["/api/now"])
        self.assertEqual([row["id"] for row in self.hub.get_devices_payload()["devices"]], ["local"])

    def test_peer_response_limit_is_512_kib(self):
        limit = 512 * 1024
        body = json.dumps(self.snapshot).encode().ljust(limit)
        self.listener.responses["/api/now"] = (200, body)
        self.assertEqual(hub.fetch_json(self.url, "/api/now", 2), self.snapshot)
        self.listener.responses["/api/now"] = (200, body + b" ")
        self.assertIsNone(hub.fetch_json(self.url, "/api/now", 2))

    def test_fetch_now_rejects_incomplete_snapshots(self):
        malformed = (
            {"device_id": "peer-id", "host": "peer-host", "t": 100, "cpu": 30, "mem": {}, "version": metrics.VERSION},
            {"device_id": "peer-id", "host": "peer-host", "t": 100, "cpu": 30, "mem": {"total": 10, "used": 5, "percent": 50},
             "swap": {"total": 0, "percent": 0}, "io": {"read": 0, "write": 0}, "version": metrics.VERSION},
            {**self.snapshot, "cpu": "bad"},
            {**self.snapshot, "host": ""},
        )
        for bad in malformed:
            with self.subTest(bad=bad):
                self.set_response("/api/now", bad)
                self.assertIsNone(self.hub._fetch_now(self.url, 2))

    def add_peer(self, device_id, version=None, status="live", url=None, name=None):
        device = hub.Device(device_id, name or device_id, "manual", url or self.url)
        snapshot = dict(self.snapshot, host=device_id, device_id=device_id + "-id",
                        version=version or metrics.VERSION)
        device.update(snapshot, 100)
        device.status = status
        self.hub._devices[device_id] = device
        return device

    def test_post_json(self):
        self.set_response("/api/update", {"state": "downloading", "target_version": "1.1.0"})
        status, data = hub.post_json(
            self.url, "/api/update", payload={"x": 1}, timeout=2,
            headers={"X-Tailpulse-Action": "update"},
        )
        self.assertEqual((status, data), (200, {"state": "downloading", "target_version": "1.1.0"}))
        path, headers = self.listener.post_requests[-1]
        self.assertEqual(path, "/api/update")
        self.assertEqual(headers.get("Content-Type"), "application/json")
        self.assertEqual(headers.get("X-Tailpulse-Action"), "update")
        self.assertEqual(headers.get("Content-Length"), "8")

        self.listener.responses["/api/update"] = (200, b"")
        self.assertEqual(hub.post_json(self.url, "/api/update", timeout=2), (200, {}))
        self.listener.responses["/api/update"] = (200, b"not json")
        self.assertEqual(hub.post_json(self.url, "/api/update", timeout=2), (200, {}))
        self.set_response("/api/update", {"error": "nope"}, status=404)
        self.assertEqual(hub.post_json(self.url, "/api/update", timeout=2), (404, {"error": "nope"}))
        self.assertEqual(hub.post_json("ftp://bad", "/api/update", timeout=2), (None, None))
        self.assertEqual(hub.post_json("http://127.0.0.1:1", "/api/update", timeout=0.2), (None, None))

    def test_device_update_state_clears_on_new_version(self):
        device = hub.Device("peer", "peer", "manual", self.url)
        device.update(dict(self.snapshot, version="1.0.2"), 100)
        device.update_state = {"state": "updating", "from_version": "1.0.2", "target_version": "1.1.0"}
        device.update(dict(self.snapshot, version="1.0.2"), 101)
        self.assertEqual(device.update_state["state"], "updating")
        device.update(dict(self.snapshot, version="1.1.0"), 102)
        self.assertIsNone(device.update_state)

        device.update_state = {"state": "updating", "from_version": "1.0.2", "target_version": None}
        device.update(dict(self.snapshot, version="1.1.0"), 103)
        self.assertIsNone(device.update_state)

        device.update_state = {"state": "updating", "from_version": "1.0.2", "target_version": "1.1.0"}
        payload = device.payload()
        self.assertEqual((payload["version"], payload["update_state"]),
                         ("1.1.0", {"state": "updating", "from_version": "1.0.2", "target_version": "1.1.0"}))

    def test_devices_payload_includes_update_info(self):
        self.add_peer("old", version="1.0.2")
        self.add_peer("new", version="1.1.0")
        self.add_peer("unknown", version="not-a-version")
        self.hub.updater = FakeUpdater()
        update_status = self.hub.updater.status()
        payload = self.hub.get_devices_payload()
        self.assertEqual(payload["hub"]["update"], update_status)
        devices = {row["id"]: row for row in payload["devices"]}
        self.assertEqual(devices["local"]["version"], metrics.VERSION)
        self.assertEqual(devices["old"]["version"], "1.0.2")
        self.assertTrue(devices["old"]["update_available"])
        self.assertFalse(devices["new"]["update_available"])
        self.assertFalse(devices["unknown"]["update_available"])
        self.assertIsNone(devices["old"]["update_state"])

    def test_trigger_peer_update_states(self):
        device = self.add_peer("peer", version="1.0.2")
        self.set_response("/api/update", {"state": "downloading", "target_version": "1.1.0"}, status=202)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual(code, 202)
        self.assertEqual((body["id"], body["state"], body["supported"], body["error"]),
                         ("peer", "updating", True, None))
        self.assertEqual(device.update_state, {
            "state": "updating", "supported": True, "error": None,
            "from_version": "1.0.2", "target_version": "1.1.0",
        })
        path, headers = self.listener.post_requests[-1]
        self.assertEqual(path, "/api/update")
        self.assertEqual(headers.get("X-Tailpulse-Action"), "update")

        self.set_response("/api/update", {"state": "up_to_date"}, status=200)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["state"], body["error"]), (200, "up_to_date", None))
        self.assertIsNone(device.update_state)

        for legacy_status in (404, 405, 501):
            with self.subTest(legacy_status=legacy_status):
                self.set_response("/api/update", {"error": "not found"}, status=legacy_status)
                code, body = self.hub.trigger_peer_update("peer")
                self.assertEqual(code, 422)
                self.assertEqual((body["state"], body["supported"]), ("unsupported", False))
                self.assertIn("older version", body["error"])
                self.assertEqual(device.update_state["state"], "unsupported")

        self.set_response("/api/update", {"error": "Disabled on peer"}, status=403)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["state"], body["error"]), (403, "disabled", "Disabled on peer"))
        self.set_response("/api/update", {}, status=403)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["error"]), (403, "Web updates are disabled on peer"))

        self.set_response("/api/update", {"error": "Boom"}, status=500)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["state"], body["error"]), (500, "error", "Boom"))
        self.set_response("/api/update", {}, status=500)
        code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["error"]), (500, "Peer returned HTTP 500"))

        device.status = "offline"
        self.assertEqual(self.hub.trigger_peer_update("peer"),
                         (409, {"id": "peer", "state": "offline", "error": "Device is offline"}))
        self.assertEqual(self.hub.trigger_peer_update("missing"), (404, {"error": "Not found"}))

        with patch.object(hub, "post_json", return_value=(None, None)):
            device.status = "live"
            code, body = self.hub.trigger_peer_update("peer")
        self.assertEqual((code, body["state"], body["error"]), (502, "error", "Could not reach peer"))
        self.assertEqual(device.update_state["state"], "error")

    def test_trigger_peer_update_local_delegates_to_updater(self):
        fake = FakeUpdater(start_result=(202, {"state": "downloading"}))
        self.hub.updater = fake
        self.assertEqual(self.hub.trigger_peer_update("local"), (202, {"state": "downloading"}))
        self.assertEqual(fake.calls, [("start_update",)])

    def test_peer_update_state_polls_failures_and_clears_legacy_cli_update(self):
        # Regression for H4: failed peer update surfaces error; legacy CLI update clears unsupported state.
        device = self.add_peer("peer", version="1.0.2")
        self.set_response("/api/update", {"state": "downloading", "target_version": "1.1.0"}, status=202)
        self.assertEqual(self.hub.trigger_peer_update("peer")[0], 202)
        self.set_response("/api/update", {"state": "error", "error": "checksum mismatch"}, status=200)
        self.hub._poll_peer(device)
        self.assertEqual(device.update_state["state"], "error")
        self.assertEqual(device.update_state["error"], "checksum mismatch")

        self.set_response("/api/update", {}, status=404)
        self.assertEqual(self.hub.trigger_peer_update("peer")[0], 422)
        self.assertEqual(device.update_state["state"], "unsupported")
        self.assertEqual(device.update_state["from_version"], "1.0.2")
        device.update(dict(self.snapshot, version="1.1.0"), 200)
        self.assertIsNone(device.update_state)

    def test_trigger_fleet_update_updates_peers_before_hub(self):
        events = []
        self.add_peer("slow", version="1.0.2", url="http://slow:61210")
        self.add_peer("legacy", version="1.0.2", url="http://legacy:61210")
        self.add_peer("fresh", version="1.1.0", url="http://fresh:61210")
        self.add_peer("offline", version="1.0.2", status="offline", url="http://offline:61210")
        fake = FakeUpdater()
        original_start = fake.start_update

        def start_update():
            events.append("hub")
            return original_start()

        fake.start_update = start_update
        self.hub.updater = fake
        responses = {
            "http://slow:61210": (202, {"state": "downloading", "target_version": "1.1.0"}),
            "http://legacy:61210": (404, {}),
        }

        def fake_post(url, endpoint, payload=None, timeout=15, headers=None):
            events.append(url)
            if url == "http://slow:61210":
                time.sleep(0.05)
            return responses[url]

        with patch.object(hub, "post_json", side_effect=fake_post):
            status, body = self.hub.trigger_fleet_update()
        self.assertEqual(status, 202)
        self.assertEqual([row["id"] for row in body["peers"]], ["legacy", "slow"])
        peers = {row["id"]: row for row in body["peers"]}
        self.assertEqual((peers["slow"]["status"], peers["slow"]["state"]), (202, "updating"))
        self.assertEqual((peers["legacy"]["status"], peers["legacy"]["state"]), (422, "unsupported"))
        self.assertEqual(body["hub"], {"status": 202, "state": "downloading", "target_version": "1.1.0"})
        self.assertEqual(events[-1], "hub")
        self.assertEqual(sorted(events[:-1]), ["http://legacy:61210", "http://slow:61210"])
        self.assertEqual(fake.calls.count(("start_update",)), 1)

    def test_trigger_fleet_update_fetches_latest_when_missing(self):
        fake = FakeUpdater(status={"latest_version": None, "update_available": False})
        fake.check_result = {"latest_version": "1.1.0", "update_available": True}
        self.hub.updater = fake
        self.add_peer("old", version="1.0.2", url="http://old:61210")
        with patch.object(hub, "post_json", return_value=(202, {"state": "downloading"})):
            status, body = self.hub.trigger_fleet_update()
        self.assertEqual(fake.calls[0][0], "check_now")
        self.assertEqual(status, 202)
        self.assertEqual(body["peers"][0]["id"], "old")
        self.assertEqual(fake.calls.count(("start_update",)), 1)

    def test_trigger_fleet_update_rejects_when_web_update_disabled(self):
        self.hub.updater = FakeUpdater(status={
            "web_update_enabled": False, "self_update_reason": "Disabled by TAILPULSE_WEB_UPDATE=0",
        })
        self.add_peer("old", version="1.0.2")
        status, body = self.hub.trigger_fleet_update()
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "Disabled by TAILPULSE_WEB_UPDATE=0")
        self.assertEqual(body["peers"], [])


class TailscaleListenerTests(unittest.TestCase):
    def watch(self, *lookups, stop_serving_after=()):
        """Run one watcher pass per lookup; return the addresses that answer after each."""
        opened, answering, results = [], [], iter(lookups)

        class LoopbackServer(server.Server):
            """Listen on loopback while reporting the requested Tailscale address."""
            def __init__(self, address, handler, hub):
                super().__init__(("127.0.0.1", 0), handler, hub)
                self.server_address = address
                opened.append(self)

            def server_close(self):
                super().server_close()
                opened.remove(self)

        def lookup():
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

        def end_pass(timeout):
            answers = []
            for listener in opened:
                connection = http.client.HTTPConnection("127.0.0.1", listener.server_port, timeout=3)
                try:
                    connection.request("GET", "/api/now")
                    with connection.getresponse() as response:
                        response.read()
                        self.assertEqual(response.status, 200)
                finally:
                    connection.close()
                answers.append(listener.server_address[0])
            answering.append(answers)
            if len(answering) in stop_serving_after:
                opened[0].shutdown()
                opened[0].thread.join(3)

        stop = SimpleNamespace(is_set=lambda: len(answering) == len(lookups), wait=end_pass)
        primary = SimpleNamespace(server_port=61210, hub=hub.Hub(demo_mode=True))
        with patch.object(server, "Server", LoopbackServer), patch.object(
            metrics, "detect_tailscale_ipv4", lookup,
        ), patch.dict(metrics._logged, clear=True), contextlib.redirect_stderr(io.StringIO()):
            server.watch_tailscale_listener(primary, stop)
        self.assertEqual(opened, [])
        return answering

    def test_listener_survives_failed_lookups(self):
        ip = "100.64.0.1"
        self.assertEqual(self.watch(None, ip, None, None, "", None, None, ip), [[]] + [[ip]] * 7)

    def test_listener_survives_lookup_exception(self):
        ip = "100.64.0.1"
        self.assertEqual(self.watch(ip, RuntimeError("lookup"), ip), [[ip]] * 3)

    def test_listener_replaced_when_it_stops_serving(self):
        ip = "100.64.0.1"
        self.assertEqual(self.watch(ip, ip, ip, stop_serving_after=(1,)), [[ip]] * 3)

    def test_listener_follows_address_change(self):
        old, new = "100.64.0.1", "100.64.0.2"
        self.assertEqual(self.watch(old, None, new, None), [[old], [old], [new], [new]])


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Demo history is seeded at construction. Keep it fixed across requests.
        cls.hub = hub.Hub(demo_mode=True)
        cls.listener = serve(server.Server(("127.0.0.1", 0), server.Handler, cls.hub), cls.addClassCleanup)

    def get(self, path, status=200):
        connection = http.client.HTTPConnection("127.0.0.1", self.listener.server_port, timeout=3)
        try:
            connection.request("GET", path)
            with connection.getresponse() as response:
                body = response.read()
                self.assertEqual(response.status, status, path)
                return body, response.headers.get_content_type()
        finally:
            connection.close()

    def get_json(self, path, status=200):
        body, content_type = self.get(path, status)
        self.assertEqual(content_type, "application/json")
        return json.loads(body)

    def test_local_metrics_and_history(self):
        now = self.get_json("/api/now")
        history = self.get_json("/api/history")
        self.assertEqual(now["host"], "nemeton")
        self.assertEqual(history[-1]["cpu"], now["cpu"])
        self.assertEqual(len(history), metrics.HISTORY_LEN)
        device_now = self.get_json("/api/devices/local/now")
        self.assertTrue(device_now.pop("_device")["is_local"])
        self.assertEqual(device_now, now)
        self.assertEqual(self.get_json("/api/devices/local/history"), history)

    def test_demo_fleet_and_remote_metrics(self):
        payload = self.get_json("/api/devices")
        devices = {row["id"]: row for row in payload["devices"]}
        self.assertEqual(set(devices), {"local", "wolfden", "wolfden-rex", "workstation"})
        self.assertEqual(payload["hub"]["device_id"], devices["local"]["now"]["device_id"])
        self.assertEqual(devices["workstation"]["status"], "offline")
        with patch.object(self.hub, "trigger_refresh", wraps=self.hub.trigger_refresh) as refresh:
            self.assertEqual(self.get_json("/api/devices?refresh=1"), payload)
        refresh.assert_called_once_with()

        peer = self.get_json("/api/devices/wolfden/now")
        self.assertFalse(peer.pop("_device")["is_local"])
        self.assertEqual(peer, devices["wolfden"]["now"])
        history = self.get_json("/api/devices/wolfden/history")
        self.assertEqual(len(history), metrics.HISTORY_LEN)
        self.assertEqual((history[-1]["t"], history[-1]["cpu"]), (peer["t"], peer["cpu"]))

    def test_unknown_device_returns_404(self):
        for endpoint in ("now", "history"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.get_json(f"/api/devices/nonexistent/{endpoint}", 404), {"error": "Not found"})

    def test_app_shell_and_service_worker(self):
        html, content_type = self.get("/")
        self.assertEqual(content_type, "text/html")
        self.assertIn("<title>nemeton · tailpulse</title>".encode(), html)
        self.assertNotIn(b"{{HOST}}", html)
        self.assertIn(b"device-nav.stuck", html)
        for marker in (
            b'id="fleet-update"',
            b'id="fleet-foot"',
            b'id="device-update"',
            b"X-Tailpulse-Action",
            b"api/update/all",
            b"api/update",
        ):
            self.assertIn(marker, html)

        body, content_type = self.get("/manifest.webmanifest")
        self.assertEqual(content_type, "application/manifest+json")
        manifest = json.loads(body)
        self.assertEqual(manifest["name"], "tailpulse · nemeton")
        self.assertEqual(manifest["start_url"], "/")
        self.assertIn("/icon-192.png", [icon["src"] for icon in manifest["icons"]])

        body, content_type = self.get("/sw.js")
        self.assertEqual(content_type, "text/javascript")
        self.assertIn(b"tailpulse-v3", body)

    def test_update_status_endpoint(self):
        status = self.get_json("/api/update")
        self.assertIn("current_version", status)
        self.assertIn("web_update_enabled", status)
        with patch.object(self.hub.updater, "check_now", wraps=self.hub.updater.check_now) as check:
            refreshed = self.get_json("/api/update?refresh=1")
        check.assert_called_once_with(force=False, min_interval=30.0)
        self.assertEqual(refreshed, status)

    def test_devices_include_update_fields(self):
        payload = self.get_json("/api/devices")
        self.assertIn("update", payload["hub"])
        for device in payload["devices"]:
            with self.subTest(device=device["id"]):
                self.assertIn("version", device)
                self.assertIn("update_state", device)
                self.assertIsInstance(device["update_available"], bool)


class UpdateApiTests(unittest.TestCase):
    def setUp(self):
        self.updater = FakeUpdater()
        self.hub = hub.Hub(hub_enabled=False, updater_instance=self.updater)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hub.peers_path = Path(directory.name) / "peers.json"
        self.listener = serve(server.Server(("127.0.0.1", 0), server.Handler, self.hub), self.addCleanup)
        self.host = f"127.0.0.1:{self.listener.server_port}"

    def request(self, method, path, headers=None, body=None, status=200):
        connection = http.client.HTTPConnection("127.0.0.1", self.listener.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            with connection.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status, path)
                return json.loads(raw)
        finally:
            connection.close()

    def test_update_status_and_refresh(self):
        self.assertEqual(self.request("GET", "/api/update"), self.updater.status_payload)
        self.updater.check_result = {"latest_version": "1.2.0"}
        data = self.request("GET", "/api/update?refresh=1")
        self.assertEqual(data["latest_version"], "1.2.0")
        self.assertEqual(self.updater.calls, [("check_now", False, 30.0)])

    def test_post_update_csrf_and_success(self):
        self.assertEqual(self.request("POST", "/api/update", body=b"{}", status=403),
                         {"error": "Missing or invalid X-Tailpulse-Action header"})
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Origin": "http://evil.example",
        }, body=b"{}", status=403), {"error": "Cross-origin request blocked"})
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Referer": "http://evil.example/page",
        }, body=b"{}", status=403), {"error": "Cross-origin request blocked"})
        self.assertEqual(self.updater.calls, [])

        expected = {"state": "downloading", "target_version": "1.1.0"}
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Origin": f"http://{self.host}",
        }, body=b"{}", status=202), expected)
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Referer": f"http://{self.host}/",
        }, body=b"{}", status=202), expected)
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update",
        }, body=b"{}", status=202), expected)
        self.assertEqual(self.updater.calls, [("start_update",)] * 3)

    def test_csrf_enforced_on_all_update_routes(self):
        for path in ("/api/update", "/api/update/all", "/api/devices/local/update"):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, body=b"{}", status=403),
                                 {"error": "Missing or invalid X-Tailpulse-Action header"})
                self.assertEqual(self.request("POST", path, headers={
                    "X-Tailpulse-Action": "update", "Origin": "http://evil.example",
                }, body=b"{}", status=403), {"error": "Cross-origin request blocked"})
                self.assertEqual(self.request("POST", path, headers={
                    "X-Tailpulse-Action": "update", "Referer": "http://evil.example/x",
                }, body=b"{}", status=403), {"error": "Cross-origin request blocked"})
                self.assertEqual(self.request("POST", path, headers={
                    "X-Tailpulse-Action": "delete",
                }, body=b"{}", status=403),
                    {"error": "Missing or invalid X-Tailpulse-Action header"})
        self.assertEqual(self.updater.calls, [])

    def test_post_fleet_update(self):
        self.assertEqual(self.request("POST", "/api/update/all", body=b"{}", status=403),
                         {"error": "Missing or invalid X-Tailpulse-Action header"})
        data = self.request("POST", "/api/update/all", headers={
            "X-Tailpulse-Action": "update", "Origin": f"http://{self.host}",
        }, body=b"{}", status=202)
        self.assertEqual(data["hub"]["status"], 202)
        self.assertEqual(data["peers"], [])
        self.assertEqual(self.updater.calls, [("start_update",)])

    def test_post_device_update(self):
        device = hub.Device("peer", "peer", "manual", "http://peer:61210")
        device.update({"version": "1.0.2"}, 100)
        self.hub._devices["peer"] = device
        with patch.object(hub, "post_json", return_value=(202, {"state": "downloading", "target_version": "1.1.0"})):
            data = self.request("POST", "/api/devices/peer/update", headers={
                "X-Tailpulse-Action": "update",
            }, body=b"{}", status=202)
        self.assertEqual((data["id"], data["state"]), ("peer", "updating"))
        self.assertEqual(device.update_state["target_version"], "1.1.0")

        with patch.object(hub, "post_json", return_value=(404, {})):
            data = self.request("POST", "/api/devices/peer/update", headers={
                "X-Tailpulse-Action": "update",
            }, body=b"{}", status=422)
        self.assertEqual((data["state"], data["supported"]), ("unsupported", False))

        self.assertEqual(self.request("POST", "/api/devices/missing/update", headers={
            "X-Tailpulse-Action": "update",
        }, body=b"{}", status=404), {"error": "Not found"})

    def test_post_device_local_update_allowed_without_origin(self):
        data = self.request("POST", "/api/devices/local/update", headers={
            "X-Tailpulse-Action": "update",
        }, body=b"{}", status=202)
        self.assertEqual(data, {"state": "downloading", "target_version": "1.1.0"})
        self.assertEqual(self.updater.calls, [("start_update",)])

    def test_post_unknown_and_body_limit(self):
        self.assertEqual(self.request("POST", "/api/nope", headers={
            "X-Tailpulse-Action": "update",
        }, body=b"{}", status=404), {"error": "Not found"})
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Content-Length": "70000",
        }, status=413), {"error": "Request body too large"})
        self.assertEqual(self.request("POST", "/api/update", headers={
            "X-Tailpulse-Action": "update", "Content-Length": "abc",
        }, status=400), {"error": "Invalid Content-Length"})
        self.assertEqual(self.updater.calls, [])
