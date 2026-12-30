"""Local system metrics and synthetic snapshots for the demo fleet."""
import ctypes
import glob
import hashlib
import http.client
import ipaddress
import json
import math
import os
import platform
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

VERSION = "1.0.2"
INTERVAL = 2.0
HISTORY_LEN = 150
TAILSCALE_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
SKIP_NICS = {
    "linux": ("lo", "docker", "veth", "br-", "tailscale", "virbr", "vnet", "cni", "flannel", "zt", "wg"),
    "macos": ("lo", "utun", "awdl", "llw", "anpi", "bridge", "gif", "stf", "ap"),
    "windows": ("loopback", "tailscale", "vethernet", "wsl", "hyper-v", "isatap", "teredo"),
}


def read_sys(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


def _subprocess_kwargs():
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


_logged = {}


def log_exception(source):
    """Log the current exception, at most once a minute per source."""
    now = time.monotonic()
    if now - _logged.get(source, -math.inf) >= 60:
        _logged[source] = now
        try:
            print(f"tailpulse: {source} failed\n{traceback.format_exc()}", file=sys.stderr, flush=True)
        except OSError:
            pass  # A full disk must not end the caller's loop.


def command_output(args, timeout):
    try:
        return subprocess.check_output(
            args, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=timeout,
            **_subprocess_kwargs(),
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def os_type():
    return {"Darwin": "macos", "Windows": "windows"}.get(platform.system(), "linux")


def get_device_id():
    system = os_type()
    identity = None
    if system == "linux":
        identity = read_sys("/etc/machine-id")
    elif system == "macos":
        output = command_output(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], 1)
        match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', output)
        if match:
            identity = match.group(1)
    elif system == "windows":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                identity = winreg.QueryValueEx(key, "MachineGuid")[0]
        except OSError:
            pass
    identity = identity or f"{uuid.getnode():012x}:{platform.node()}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def os_name():
    system = os_type()
    if system == "macos":
        version = command_output(["sw_vers", "-productVersion"], 1) or platform.mac_ver()[0]
        return f"macOS {version}".rstrip()
    if system == "windows":
        if hasattr(sys, "getwindowsversion") and sys.getwindowsversion().build >= 22000:
            return "Windows 11"
        return f"Windows {platform.release() or '10'}"

    try:
        pretty_name = platform.freedesktop_os_release().get("PRETTY_NAME")
        if pretty_name:
            return pretty_name
    except (AttributeError, OSError):
        pass
    release = {}
    for line in (read_sys("/etc/os-release") or "").splitlines():
        key, _, value = line.partition("=")
        if key in ("PRETTY_NAME", "NAME"):
            try:
                release[key] = " ".join(shlex.split(value))
            except ValueError:
                continue
    return release.get("PRETTY_NAME") or release.get("NAME") or "Linux"


_MACOS_TEMP_EXCLUDE = (
    "gas gauge", "battery", "nand", "tdev", "charger", "wireless", "wifi",
    "bluetooth", "display", "lcd", "trackpad", "palm", "ambient", "airflow",
    "gpu", "ane", "isp",
)
_MACOS_HID = None


def _load_macos_hid():
    global _MACOS_HID
    if _MACOS_HID is not None:
        return _MACOS_HID
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    c_void_p = ctypes.c_void_p
    c_int32 = ctypes.c_int32
    c_int64 = ctypes.c_int64
    c_uint32 = ctypes.c_uint32
    c_ulong = ctypes.c_ulong
    c_char_p = ctypes.c_char_p
    c_double = ctypes.c_double

    cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFNumberCreate.argtypes = [c_void_p, c_int32, c_void_p]
    cf.CFNumberCreate.restype = c_void_p
    cf.CFDictionaryCreateMutable.argtypes = [c_void_p, c_int64, c_void_p, c_void_p]
    cf.CFDictionaryCreateMutable.restype = c_void_p
    cf.CFDictionarySetValue.argtypes = [c_void_p, c_void_p, c_void_p]
    cf.CFDictionarySetValue.restype = None
    cf.CFArrayGetCount.argtypes = [c_void_p]
    cf.CFArrayGetCount.restype = c_int64
    cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_int64]
    cf.CFArrayGetValueAtIndex.restype = c_void_p
    cf.CFGetTypeID.argtypes = [c_void_p]
    cf.CFGetTypeID.restype = c_ulong
    cf.CFStringGetTypeID.argtypes = []
    cf.CFStringGetTypeID.restype = c_ulong
    cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_int64, c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFRelease.argtypes = [c_void_p]
    cf.CFRelease.restype = None

    iokit.IOHIDEventSystemClientCreate.argtypes = [c_void_p]
    iokit.IOHIDEventSystemClientCreate.restype = c_void_p
    iokit.IOHIDEventSystemClientSetMatching.argtypes = [c_void_p, c_void_p]
    iokit.IOHIDEventSystemClientSetMatching.restype = None
    iokit.IOHIDEventSystemClientCopyServices.argtypes = [c_void_p]
    iokit.IOHIDEventSystemClientCopyServices.restype = c_void_p
    iokit.IOHIDServiceClientCopyProperty.argtypes = [c_void_p, c_void_p]
    iokit.IOHIDServiceClientCopyProperty.restype = c_void_p
    iokit.IOHIDServiceClientCopyEvent.argtypes = [c_void_p, c_int64, c_int32, c_int64]
    iokit.IOHIDServiceClientCopyEvent.restype = c_void_p
    iokit.IOHIDEventGetFloatValue.argtypes = [c_void_p, c_int32]
    iokit.IOHIDEventGetFloatValue.restype = c_double

    _MACOS_HID = (cf, iokit)
    return _MACOS_HID


def _read_macos_hid_temperatures():
    """Read raw (product_name, celsius) pairs from macOS IOHID thermal sensors."""
    try:
        cf, iokit = _load_macos_hid()
    except (OSError, AttributeError):
        return []

    k_utf8 = 0x08000100
    k_sint32 = 3
    k_temp_event = 15
    readings = []
    client = matching = services = prod_key = None
    try:
        key_cb = ctypes.c_void_p(ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")))
        val_cb = ctypes.c_void_p(ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
        matching = cf.CFDictionaryCreateMutable(None, 0, key_cb, val_cb)
        if not matching:
            return []
        for key, value in (("PrimaryUsagePage", 0xFF00), ("PrimaryUsage", 5)):
            ks = cf.CFStringCreateWithCString(None, key.encode("utf-8"), k_utf8)
            num = ctypes.c_int32(value)
            ns = cf.CFNumberCreate(None, k_sint32, ctypes.byref(num))
            try:
                if ks and ns:
                    cf.CFDictionarySetValue(matching, ks, ns)
            finally:
                if ks:
                    cf.CFRelease(ks)
                if ns:
                    cf.CFRelease(ns)

        client = iokit.IOHIDEventSystemClientCreate(None)
        if not client:
            return []
        iokit.IOHIDEventSystemClientSetMatching(client, matching)
        services = iokit.IOHIDEventSystemClientCopyServices(client)
        if not services:
            return []

        prod_key = cf.CFStringCreateWithCString(None, b"Product", k_utf8)
        if not prod_key:
            return []
        str_type = cf.CFStringGetTypeID()
        buf = ctypes.create_string_buffer(256)
        count = cf.CFArrayGetCount(services)
        for index in range(count):
            svc = cf.CFArrayGetValueAtIndex(services, index)
            if not svc:
                continue
            prop = iokit.IOHIDServiceClientCopyProperty(svc, prod_key)
            name = ""
            try:
                if prop and cf.CFGetTypeID(prop) == str_type:
                    if cf.CFStringGetCString(prop, buf, len(buf), k_utf8):
                        name = buf.value.decode("utf-8", errors="replace")
            finally:
                if prop:
                    cf.CFRelease(prop)

            event = iokit.IOHIDServiceClientCopyEvent(svc, k_temp_event, 0, 0)
            try:
                if event:
                    temp = iokit.IOHIDEventGetFloatValue(event, k_temp_event << 16)
                    if math.isfinite(temp) and 0 < temp < 130:
                        readings.append((name, float(temp)))
            finally:
                if event:
                    cf.CFRelease(event)
    except (OSError, ValueError, TypeError, ctypes.ArgumentError):
        return []
    finally:
        if prod_key:
            cf.CFRelease(prod_key)
        if services:
            cf.CFRelease(services)
        if client:
            cf.CFRelease(client)
        if matching:
            cf.CFRelease(matching)
    return readings


def macos_temperatures(reader=None):
    """CPU/SoC die temperature and per-sensor temps from macOS IOHID sensors."""
    try:
        raw = (reader or _read_macos_hid_temperatures)()
    except Exception:
        return None, []
    candidates = []
    for name, value in raw or ():
        if not isinstance(name, str) or type(value) not in (int, float):
            continue
        if not math.isfinite(value) or not (0 < value < 130):
            continue
        lowered = name.lower()
        if any(token in lowered for token in _MACOS_TEMP_EXCLUDE):
            continue
        candidates.append((lowered, float(value)))

    tiers = (
        lambda n: "pmu tdie" in n,
        lambda n: "pacc mtr temp" in n or "eacc mtr temp" in n,
        lambda n: "pmgr soc" in n or "soc mtr temp" in n or "die temp" in n or "cpu" in n,
    )
    selected = []
    for matcher in tiers:
        selected = [value for name, value in candidates if matcher(name)]
        if selected:
            break
    if not selected:
        return None, []
    pkg = sum(selected) / len(selected)
    cores = [round(value) for value in selected] if len(selected) > 1 else []
    return pkg, cores


def temperatures(psutil):
    """CPU package temperature plus per-core temps, across Linux and macOS."""
    system = os_type()
    if system == "macos":
        return macos_temperatures()
    if system != "linux":
        return None, []
    try:
        t = psutil.sensors_temperatures()
    except (AttributeError, OSError, NotImplementedError):
        return None, []
    pkg, cores = None, []
    for e in t.get("coretemp", []):  # Intel
        if e.current is None or not math.isfinite(e.current):
            continue
        if e.label.startswith("Package"):
            pkg = e.current
        elif e.label.startswith("Core"):
            cores.append(round(e.current))
    for chip in ("k10temp", "zenpower"):  # AMD
        for e in t.get(chip, []):
            if e.current is None or not math.isfinite(e.current):
                continue
            if pkg is None and e.label in ("Tctl", "Tdie", ""):
                pkg = e.current
            elif e.label.startswith("Tccd"):
                cores.append(round(e.current))
    for chip in ("cpu_thermal", "soc_thermal", "cpu-thermal"):  # Raspberry Pi, ARM SoCs
        if pkg is None and t.get(chip):
            value = t[chip][0].current
            if value is not None and math.isfinite(value):
                pkg = value
    if pkg is None:
        vals = [e.current for v in t.values() for e in v if e.current and 0 < e.current < 130]
        pkg = max(vals) if vals else None
    return pkg, cores


def linux_battery_details():
    bats = sorted(glob.glob("/sys/class/power_supply/BAT*/"))
    if not bats:
        return None, None, ""
    base = Path(bats[0])
    watts = None
    try:
        power = read_sys(base / "power_now")
        if power is not None:
            watts = int(power) / 1e6
        else:
            watts = int(read_sys(base / "current_now")) * int(read_sys(base / "voltage_now")) / 1e12
    except (TypeError, ValueError):
        pass
    health = None
    for capacity in ("charge_full", "energy_full"):
        try:
            full = int(read_sys(base / capacity))
            design = int(read_sys(base / (capacity + "_design")))
            health = round(full / design * 100)
            break
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return watts, health, read_sys(base / "status") or ""


def linux_plugged():
    supplies = [Path(path) for path in glob.glob("/sys/class/power_supply/*/")]
    online = {read_sys(supply / "online") for supply in supplies if read_sys(supply / "type") != "Battery"} - {None}
    # 1 is a fixed supply, 2 a programmable one (USB-C PD).
    return online != {"0"} if online else None


def macos_battery_details(plugged, percent):
    output = command_output(["ioreg", "-rc", "AppleSmartBattery"], 1)
    fields = dict(re.findall(r'"([^"]+)"\s*=\s*(-?\d+|Yes|No)\s*$', output, re.MULTILINE))
    watts = health = None
    if "Amperage" in fields and "Voltage" in fields:
        amps = int(fields["Amperage"])
        # ioreg can print signed amperage as an unsigned 64-bit integer.
        if amps >= 2 ** 63:
            amps -= 2 ** 64
        watts = abs(amps) * int(fields["Voltage"]) / 1e6
    design = int(fields.get("DesignCapacity", 0))
    capacity = int(fields.get("AppleRawMaxCapacity", fields.get("MaxCapacity", 0)))
    if design > 0 and capacity > 0:
        health = round(capacity / design * 100)
    if "ExternalConnected" in fields:
        plugged = fields["ExternalConnected"] == "Yes"
    if "IsCharging" in fields:
        status = "Charging" if fields["IsCharging"] == "Yes" else ("Full" if plugged else "Discharging")
    else:
        status = battery_status(plugged, percent)
    return watts, health, status, plugged


def battery_status(plugged, percent):
    if plugged:
        return "Full" if percent >= 99 else "Charging"
    return "Discharging" if plugged is False else ""


def battery(psutil):
    try:
        battery_info = psutil.sensors_battery()
    except (AttributeError, OSError, NotImplementedError):
        return None
    if battery_info is None:
        return None
    plugged, percent = battery_info.power_plugged, battery_info.percent
    system = os_type()
    if system == "linux":
        watts, health, status = linux_battery_details()
        # psutil only knows adapters named AC0/AC, so it can report None while plugged in.
        if plugged is None:
            plugged = linux_plugged()
    elif system == "macos":
        watts, health, status, plugged = macos_battery_details(plugged, percent)
    else:
        watts, health, status = None, None, battery_status(plugged, percent)
    secs = battery_info.secsleft
    return {
        "percent": round(percent, 1),
        "plugged": plugged,
        "status": status,
        "secsleft": secs if isinstance(secs, int) and secs > 0 else None,
        "watts": round(watts, 1) if watts is not None else None,
        "health": health,
    }


def net_bytes(psutil):
    system = os_type()
    skip = SKIP_NICS[system]
    rx = tx = 0
    for name, counters in (psutil.net_io_counters(pernic=True) or {}).items():
        if system == "windows":
            if any(part in name.lower() for part in skip):
                continue
        elif name.startswith(skip):
            continue
        rx += counters.bytes_recv
        tx += counters.bytes_sent
    return rx, tx


def disks(psutil):
    system = os_type()
    root = os.environ.get("SystemDrive", "C:").rstrip("\\/") + "\\" if system == "windows" else "/"
    seen, out = {}, []
    for partition in psutil.disk_partitions(all=False):
        mount, fstype = partition.mountpoint, partition.fstype
        if system == "windows":
            if not fstype or "cdrom" in partition.opts.lower():
                continue
        elif system == "macos":
            if fstype in ("devfs", "autofs", "nullfs") or mount.startswith(
                ("/System/Volumes/", "/dev", "/private/var/vm")
            ):
                continue
        elif fstype in ("squashfs", "overlay", "tmpfs") or mount.startswith(
            ("/var/", "/snap", "/run", "/proc", "/sys")
        ):
            continue
        if partition.device not in seen or len(mount) < len(seen[partition.device]):
            seen[partition.device] = mount
    for device, mount in seen.items():
        try:
            usage = psutil.disk_usage(mount)
        except OSError:
            continue
        out.append({
            "mount": mount, "device": device.split("/")[-1], "total": usage.total,
            "used": usage.used, "percent": usage.percent,
        })
    out.sort(key=lambda disk: (disk["mount"].lower() != root.lower(), disk["mount"]))
    return out


def top_processes(psutil, ncpu, n=6):
    procs = []
    windows = os_type() == "windows"
    # psutil can raise SystemError when macOS refuses to return a command line.
    errors = (psutil.NoSuchProcess, psutil.AccessDenied, OSError, SystemError)
    try:
        # Read each process here: an error inside process_iter() would end the iteration.
        for process in psutil.process_iter():
            try:
                info = process.as_dict(["name", "cpu_percent", "memory_info"])
                if info["cpu_percent"] is None or (windows and (
                    process.pid == 0 or (info["name"] or "").lower() == "system idle process"
                )):
                    continue
                procs.append({
                    "name": info["name"] or "?",
                    "cpu": round(info["cpu_percent"] / (ncpu or 1), 1),
                    "mem": info["memory_info"].rss if info["memory_info"] else 0,
                })
            except errors:
                continue
    except errors:
        pass
    procs.sort(key=lambda process: process["cpu"], reverse=True)
    return procs[:n]


def load_avg(psutil):
    for module in (os, psutil):
        try:
            return [round(value, 2) for value in module.getloadavg()]
        except (AttributeError, OSError, NotImplementedError):
            continue
    return None


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2)
        self.sock.connect(self.unix_path)


def windows_containers():
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        output = subprocess.check_output(
            [docker, "ps", "-a", "--format", "{{json .}}"], stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=2, **_subprocess_kwargs(),
        )
        rows = [json.loads(line) for line in output.splitlines() if line.strip()]
        return [
            {"name": row["Names"], "state": row["State"], "status": row["Status"], "image": row["Image"]}
            for row in rows
        ]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return None


def containers():
    """Return Docker containers, or None when Docker is unavailable."""
    system = os_type()
    if system == "windows":
        return windows_containers()
    override = os.environ.get("TAILPULSE_DOCKER_SOCK")
    paths = (override or "/var/run/docker.sock",)
    if system == "macos" and not override:
        paths = (
            "~/.docker/run/docker.sock", "/var/run/docker.sock",
            "~/.orbstack/run/docker.sock", "~/.colima/default/docker.sock",
        )
    for path in paths:
        path = Path(path).expanduser()
        connection = UnixHTTP(str(path))
        try:
            if not path.is_socket():
                continue
            connection.request("GET", "/containers/json?all=1")
            response = connection.getresponse()
            if response.status != 200:
                continue
            rows = json.loads(response.read())
            if isinstance(rows, list):
                return [
                    {"name": row["Names"][0].lstrip("/"), "state": row["State"],
                     "status": row["Status"], "image": row["Image"].split("/")[-1]}
                    for row in rows
                ]
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
            continue
        finally:
            connection.close()
    return None


def find_tailscale_bin():
    binary = shutil.which("tailscale")
    if binary:
        return binary
    system = os_type()
    if system == "macos":
        path = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    elif system == "windows":
        path = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Tailscale", "tailscale.exe")
    else:
        return None
    return path if os.path.isfile(path) else None


def is_tailscale_interface(name):
    if not isinstance(name, str):
        return False
    lowered = name.lower()
    system = os_type()
    if system == "linux":
        return lowered.startswith("tailscale")
    if system == "windows":
        return "tailscale" in lowered
    return lowered.startswith(("tailscale", "utun"))


def is_tailscale_ipv4(ip):
    try:
        return isinstance(ip, str) and ipaddress.IPv4Address(ip) in TAILSCALE_NETWORK
    except ValueError:
        return False


def detect_tailscale_ipv4():
    binary = find_tailscale_bin()
    if binary:
        for ip in command_output([binary, "ip", "-4"], 2).splitlines():
            if is_tailscale_ipv4(ip.strip()):
                return ip.strip()
        return None
    psutil = sys.modules.get("psutil")
    if psutil is not None:
        try:
            for ifname, addresses in psutil.net_if_addrs().items():
                if not is_tailscale_interface(ifname):
                    continue
                for address in addresses:
                    if address.family == socket.AF_INET and is_tailscale_ipv4(address.address):
                        return address.address
        except OSError:
            pass
    return None


def read_tailscale_status():
    binary = find_tailscale_bin()
    if binary:
        try:
            status = json.loads(command_output([binary, "status", "--json"], 3))
        except ValueError:
            return None
        if isinstance(status, dict):
            return status
    return None


def disk_bytes(psutil):
    counters = psutil.disk_io_counters()
    return (counters.read_bytes, counters.write_bytes) if counters else (0, 0)


def cpu_freq(psutil):
    try:
        freq = psutil.cpu_freq()
        return round(freq.current) if freq and freq.current else None
    except (OSError, NotImplementedError, AttributeError):
        return None


class LocalSampler:
    def __init__(self, psutil):
        self.psutil = psutil
        self.ncpu = psutil.cpu_count() or 1
        self.identity = {
            "version": VERSION, "device_id": get_device_id(), "host": platform.node(),
            "os": os_name(), "os_type": os_type(), "kernel": platform.release(),
        }
        psutil.cpu_percent(percpu=True)
        top_processes(psutil, self.ncpu)
        self.prev_t = time.monotonic()
        self.prev_net = net_bytes(psutil)
        self.prev_disk = disk_bytes(psutil)
        self.slow_at = 0.0
        self.slow = {}

    def sample(self):
        psutil = self.psutil
        t, tick = time.time(), time.monotonic()
        dt = max(tick - self.prev_t, 0.001)
        cores = psutil.cpu_percent(percpu=True)
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        net, dsk = net_bytes(psutil), disk_bytes(psutil)
        rx, tx = (max(0, new - old) / dt for new, old in zip(net, self.prev_net))
        rd, wr = (max(0, new - old) / dt for new, old in zip(dsk, self.prev_disk))
        self.prev_t, self.prev_net, self.prev_disk = tick, net, dsk
        pkg, core_temps = temperatures(psutil)
        if not self.slow or tick - self.slow_at >= 10:
            self.slow = {"disks": disks(psutil), "containers": containers()}
            self.slow_at = tick
        return {
            **self.identity,
            "t": t,
            "uptime": t - psutil.boot_time(),
            "cpu": round(sum(cores) / len(cores), 1) if cores else 0.0,
            "cores": [round(c) for c in cores],
            "freq": cpu_freq(psutil),
            "load": load_avg(psutil),
            "ncpu": self.ncpu,
            "mem": {"total": vm.total, "used": vm.total - vm.available, "percent": vm.percent},
            "swap": {"total": sw.total, "used": sw.used, "percent": sw.percent},
            "temp": round(pkg) if pkg is not None else None,
            "core_temps": core_temps,
            "battery": battery(psutil),
            "net": {"rx": rx, "tx": tx},
            "io": {"read": rd, "write": wr},
            "procs": top_processes(psutil, self.ncpu),
            **self.slow,
        }


DEMO_PROFILES = {
    "linux": ("nemeton", "linux", "Ubuntu 24.04 LTS", "6.8.0-49-generic", "ea90fbc714b978a6"),
    "macos": ("wolfden", "macos", "macOS 15.5", "24.5.0", "c480147bf0688770"),
    "macos_desktop": ("wolfden-rex", "macos", "macOS 15.5", "24.5.0", "e449a450624af87f"),
    "windows": ("workstation", "windows", "Windows 11", "10.0.26100", "f6dc7b6be9ed1acd"),
}


def demo_snapshot(t, boot, profile="linux"):
    def wave(period, phase=0):
        return (math.sin(t / period + phase) + 1) / 2

    host, system, label, kernel, device_id = DEMO_PROFILES[profile]
    linux = system == "linux"
    cpu = 18 + 34 * wave(23) * wave(61, 1) + random.uniform(0, 6)
    cores = [max(1, min(100, cpu + random.uniform(-14, 22))) for _ in range(8)]
    rx = 2.5e6 * wave(17, 2) ** 3 + random.uniform(2e4, 9e4)
    tx = 4.0e5 * wave(29) ** 2 + random.uniform(1e4, 4e4)
    gb = 1024 ** 3
    snapshot = {
        "t": t, "version": VERSION, "host": host, "os": label, "kernel": kernel,
        "device_id": device_id, "os_type": system,
        "uptime": t - boot, "cpu": round(cpu, 1), "cores": [round(c) for c in cores], "freq": 3400,
        "load": [round(cpu / 100 * 8 * 0.6, 2), 1.87, 1.52] if system != "windows" else None, "ncpu": 8,
        "mem": {"total": 32 * gb, "used": int((11.4 + 1.2 * wave(41)) * gb), "percent": round((11.4 + 1.2 * wave(41)) / 32 * 100, 1)},
        "swap": {"total": 8 * gb, "used": int(0.2 * gb), "percent": 2.5},
        "temp": round(46 + 14 * cpu / 100) if linux else None,
        "core_temps": [round(44 + 14 * c / 100) for c in cores[:4]] if linux else [],
        "battery": {"percent": 84.0, "plugged": True, "status": "Charging", "secsleft": None, "watts": 18.4, "health": 96}
        if profile in ("linux", "macos") else None,
        "net": {"rx": rx, "tx": tx},
        "io": {"read": random.uniform(0, 6e5), "write": 1.2e6 * wave(13) ** 4},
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


    if not linux:
        mount, device = ("C:\\", "C:") if system == "windows" else ("/", "disk3s1")
        snapshot["disks"] = [dict(snapshot["disks"][0], mount=mount, device=device)]
        snapshot["containers"] = None
        names = {
            "macos": ("WindowServer", "Safari", "Code", "Finder", "tailscaled", "kernel_task"),
            "windows": ("MsMpEng.exe", "explorer.exe", "chrome.exe", "dwm.exe", "tailscaled.exe", "svchost.exe"),
        }
        for process, name in zip(snapshot["procs"], names[system]):
            process["name"] = name
    if profile == "macos":
        snapshot["battery"].update(plugged=False, status="Discharging", secsleft=15600, watts=9.6)
    return snapshot
