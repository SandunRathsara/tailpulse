"""Check GitHub Releases and perform verified, atomic self-updates."""
import hashlib
import hmac
import http.client
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

if __package__:
    from . import metrics
else:
    import metrics

DEFAULT_REPO = "SandunRathsara/tailpulse"
DEFAULT_API_BASE = "https://api.github.com"
DEFAULT_CHECK_INTERVAL = 6 * 3600
MIN_CHECK_INTERVAL = 300
MIN_MANUAL_REFRESH = 30.0
STARTUP_CHECK_DELAY = 5.0
MAX_API_BYTES = 512 * 1024
MAX_SUMS_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_EXTRACT_BYTES = 50 * 1024 * 1024
MAX_EXTRACT_FILES = 500
MAX_NOTES_CHARS = 1500
ACTIVE_STATES = ("downloading", "verifying", "installing", "restarting")
REQUIRED_APP_FILES = ("server.py", "hub.py", "metrics.py", "updater.py", "web/index.html")
SEMVER_RE = re.compile(r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
VERSION_LINE_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})
ALLOWED_API_HOSTS = frozenset({"api.github.com"})


class UpdateError(RuntimeError):
    """Raised when downloading, verifying, or installing a release fails."""


def parse_semver(value):
    """Parse strict SemVer X.Y.Z (optional leading v). Rejects prereleases."""
    if not isinstance(value, str):
        return None
    match = SEMVER_RE.fullmatch(value.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def normalize_version(value):
    parsed = parse_semver(value)
    if parsed is None:
        return None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2]}"


def is_newer(candidate, current):
    """Return True iff candidate and current are valid SemVer and candidate > current."""
    cand = parse_semver(candidate)
    curr = parse_semver(current)
    return cand is not None and curr is not None and cand > curr


def configured_repo(repo=None):
    return (repo or os.environ.get("TAILPULSE_REPO") or DEFAULT_REPO).strip("/")


def configured_api_base(api_base=None):
    return (api_base or os.environ.get("TAILPULSE_GITHUB_API") or DEFAULT_API_BASE).rstrip("/")


def configured_check_interval(interval=None):
    if interval is not None:
        return max(1, int(interval))
    raw = os.environ.get("TAILPULSE_UPDATE_INTERVAL", "").strip()
    if raw:
        try:
            return max(MIN_CHECK_INTERVAL, int(raw))
        except ValueError:
            pass
    return DEFAULT_CHECK_INTERVAL


def web_update_enabled(demo_mode=False):
    if demo_mode:
        return False
    return os.environ.get("TAILPULSE_WEB_UPDATE", "1").strip() != "0"


def update_check_enabled(demo_mode=False):
    if demo_mode:
        return False
    return os.environ.get("TAILPULSE_UPDATE_CHECK", "1").strip() != "0"


def _origin_allowed(url, allowed_hosts, allow_origins=None):
    parts = urllib.parse.urlsplit(url)
    if allow_origins:
        return (parts.scheme.lower(), parts.netloc.lower()) in allow_origins
    return parts.scheme.lower() == "https" and (parts.hostname or "").lower() in allowed_hosts


def _is_allowed_asset_url(url, repo, tag, allow_origins=None):
    if allow_origins:
        return _origin_allowed(url, ALLOWED_DOWNLOAD_HOSTS, allow_origins)
    parts = urllib.parse.urlsplit(url)
    return (
        parts.scheme.lower() == "https"
        and parts.netloc.lower() == "github.com"
        and parts.path.startswith(f"/{repo}/releases/download/{tag}/")
    )


def _safe_release_url(url, repo, tag):
    fallback = f"https://github.com/{repo}/releases/tag/{tag}"
    if not isinstance(url, str):
        return fallback
    parts = urllib.parse.urlsplit(url)
    if (
        parts.scheme.lower() == "https"
        and parts.netloc.lower() == "github.com"
        and parts.path.startswith(f"/{repo}/releases/")
    ):
        return url
    return fallback


class _PinnedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts, allow_origins=None):
        self._allowed_hosts = allowed_hosts
        self._allow_origins = allow_origins

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _origin_allowed(resolved, self._allowed_hosts, self._allow_origins):
            raise UpdateError(f"Blocked redirect to untrusted host: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _build_opener(allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, allow_origins=None):
    return urllib.request.build_opener(_PinnedRedirectHandler(allowed_hosts, allow_origins))


def fetch_latest_release(repo=None, api_base=None, timeout=10, etag=None, allow_origins=None):
    """Fetch the latest non-draft, non-prerelease GitHub Release metadata."""
    repo = configured_repo(repo)
    base = configured_api_base(api_base)
    url = f"{base}/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"tailpulse/{metrics.VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_opener(ALLOWED_API_HOSTS, allow_origins)
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_API_BYTES + 1)
            if len(body) > MAX_API_BYTES:
                raise UpdateError("GitHub release metadata exceeded size limit")
            resp_etag = response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        if code == 304:
            return {"not_modified": True, "etag": etag}
        if code == 404:
            return None
        raise UpdateError(f"GitHub API returned HTTP {code}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"Could not reach GitHub releases API: {exc}") from exc

    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError("Invalid JSON from GitHub releases API") from exc
    if not isinstance(data, dict):
        raise UpdateError("Unexpected release payload from GitHub API")
    if data.get("draft") or data.get("prerelease"):
        return None

    tag = data.get("tag_name")
    version = normalize_version(tag)
    if not isinstance(tag, str) or version is None:
        return None

    assets = {}
    raw_assets = data.get("assets")
    if isinstance(raw_assets, list):
        for item in raw_assets:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            dl_url = item.get("browser_download_url")
            if (
                isinstance(name, str)
                and isinstance(dl_url, str)
                and _is_allowed_asset_url(dl_url, repo, tag, allow_origins)
            ):
                assets[name] = dl_url

    notes = data.get("body")
    notes = notes.strip()[:MAX_NOTES_CHARS] if isinstance(notes, str) else ""
    published_at = data.get("published_at")
    return {
        "tag": tag,
        "version": version,
        "url": _safe_release_url(data.get("html_url"), repo, tag),
        "published_at": published_at if isinstance(published_at, str) else None,
        "notes": notes,
        "assets": assets,
        "etag": resp_etag,
    }


def _copy_limited(src, out, total_bytes, max_bytes, err_msg):
    while True:
        chunk = src.read(65536)
        if not chunk:
            return total_bytes
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise UpdateError(err_msg)
        out.write(chunk)


def download_to_file(url, dest_path, max_bytes=MAX_ARCHIVE_BYTES, timeout=30, allow_origins=None):
    """Stream a release asset to dest_path with origin pinning and a size cap."""
    if not _origin_allowed(url, ALLOWED_DOWNLOAD_HOSTS, allow_origins):
        raise UpdateError(f"Refused download from untrusted URL: {url}")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"tailpulse/{metrics.VERSION}"},
        method="GET",
    )
    opener = _build_opener(ALLOWED_DOWNLOAD_HOSTS, allow_origins)
    try:
        with opener.open(request, timeout=timeout) as response, open(dest_path, "wb") as out:
            return _copy_limited(
                response, out, 0, max_bytes, "Downloaded release asset exceeded size limit",
            )
    except UpdateError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"Failed to download {url}: {exc}") from exc


def parse_sha256sums(text):
    """Parse standard sha256sum output into {filename: lowercase_hex}."""
    sums = {}
    if not isinstance(text, str):
        return sums
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest, name = match.group(1).lower(), match.group(2).strip()
        if name.startswith("./"):
            name = name[2:]
        sums[name] = digest
    return sums


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path, expected_hex):
    if not isinstance(expected_hex, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hex):
        raise UpdateError("Invalid expected SHA256 digest")
    actual = sha256_file(path)
    if not hmac.compare_digest(actual.lower(), expected_hex.lower()):
        raise UpdateError("SHA256 checksum mismatch for downloaded archive")
    return True


def _safe_rel_parts(raw_name):
    if not raw_name or "\x00" in raw_name:
        raise UpdateError(f"Invalid archive member path: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise UpdateError(f"Absolute path not allowed in archive: {raw_name!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise UpdateError(f"Path traversal not allowed in archive: {raw_name!r}")
    return parts


def _strip_common_root(all_parts):
    non_empty = [parts for parts in all_parts if parts]
    if not non_empty:
        return None
    first = non_empty[0][0]
    if all(parts[0] == first and len(parts) >= 1 for parts in non_empty):
        if any(len(parts) > 1 for parts in non_empty):
            return first
    return None


def _resolve_within(dest_root, rel_parts):
    target = (dest_root / Path(*rel_parts)).resolve()
    if os.path.commonpath([str(dest_root), str(target)]) != str(dest_root):
        raise UpdateError(f"Archive entry escapes destination: {rel_parts}")
    return target


def safe_extract_tar(archive_path, dest_dir):
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        if len(members) > MAX_EXTRACT_FILES:
            raise UpdateError("Archive contains too many entries")
        parsed = []
        for member in members:
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise UpdateError(f"Unsupported entry type in archive: {member.name!r}")
            parsed.append((member, _safe_rel_parts(member.name)))
        prefix = _strip_common_root([parts for _, parts in parsed])
        total_bytes = 0
        for member, parts in parsed:
            rel = parts[1:] if prefix and parts and parts[0] == prefix else parts
            if not rel:
                continue
            target = _resolve_within(dest_root, rel)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise UpdateError(f"Could not read archive entry: {member.name!r}")
            with src, open(target, "wb") as out:
                total_bytes = _copy_limited(
                    src, out, total_bytes, MAX_EXTRACT_BYTES, "Extracted archive exceeded size limit",
                )


def safe_extract_zip(archive_path, dest_dir):
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EXTRACT_FILES:
            raise UpdateError("Archive contains too many entries")
        parsed = []
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise UpdateError(f"Symlink not allowed in archive: {info.filename!r}")
            parsed.append((info, _safe_rel_parts(info.filename)))
        prefix = _strip_common_root([parts for _, parts in parsed])
        total_bytes = 0
        for info, parts in parsed:
            rel = parts[1:] if prefix and parts and parts[0] == prefix else parts
            if not rel:
                continue
            target = _resolve_within(dest_root, rel)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as out:
                total_bytes = _copy_limited(
                    src, out, total_bytes, MAX_EXTRACT_BYTES, "Extracted archive exceeded size limit",
                )


def validate_extracted_app(stage_dir, expected_version=None):
    """Ensure extracted release contains valid, compilable app files and expected VERSION."""
    app_dir = Path(stage_dir) / "app"
    if not app_dir.is_dir():
        raise UpdateError("Release archive is missing app/ directory")
    for rel in REQUIRED_APP_FILES:
        if not (app_dir / rel).is_file():
            raise UpdateError(f"Release archive is missing app/{rel}")
    for py_file in sorted(app_dir.rglob("*.py")):
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            raise UpdateError(f"Bytecode compilation failed for {py_file.name}: {exc}") from exc
    metrics_text = (app_dir / "metrics.py").read_text(encoding="utf-8")
    match = VERSION_LINE_RE.search(metrics_text)
    found_version = normalize_version(match.group(1)) if match else None
    if found_version is None:
        raise UpdateError("Release archive has invalid VERSION in app/metrics.py")
    if expected_version is not None:
        want = normalize_version(expected_version)
        if want is None or found_version != want:
            raise UpdateError(
                f"Release archive VERSION ({found_version}) does not match expected ({expected_version})"
            )
    return found_version


def detect_install_layout(app_dir=None):
    """Return (can_update, install_root, bin_dir, reason)."""
    resolved_app = Path(app_dir).resolve() if app_dir else Path(__file__).resolve().parent
    install_root = resolved_app.parent
    if (install_root / ".git").exists():
        return (False, install_root, None, "Running from a git checkout")
    if not (resolved_app / "server.py").is_file():
        return (False, install_root, None, "Unsupported installation layout")
    if not (os.access(str(install_root), os.W_OK) and os.access(str(resolved_app), os.W_OK)):
        return (False, install_root, None, "Installation directory is not writable")
    bin_dir = None
    if metrics.os_type() == "windows":
        candidate = install_root / "bin"
        if candidate.is_dir():
            bin_dir = candidate
    else:
        candidate = Path.home() / ".local" / "bin"
        if (candidate / "tailpulse").is_file() and os.access(str(candidate), os.W_OK):
            bin_dir = candidate
    return (True, install_root, bin_dir, None)


def _atomic_copy_file(src, dest, mode=None):
    dest = Path(dest)
    fd, tmp_name = tempfile.mkstemp(prefix=".tailpulse-update-", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
        if mode is not None and os.name != "nt":
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _rename_with_retry(rename_fn, src, dst, attempts=5, delay=0.1):
    """Retry brief PermissionError (e.g., Windows AV/file handle locks) during directory swap."""
    for attempt in range(attempts):
        try:
            rename_fn(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay)


def atomic_swap(install_root, stage_dir, bin_dir=None, rename_fn=os.rename):
    """Replace install_root/app with stage_dir/app, keeping app.prev and rolling back on failure."""
    install_root = Path(install_root)
    stage_dir = Path(stage_dir)
    app_dir = install_root / "app"
    new_dir = install_root / "app.new"
    prev_dir = install_root / "app.prev"

    if not (stage_dir / "app").is_dir():
        raise UpdateError("Staged release is missing app/")
    if new_dir.exists():
        shutil.rmtree(new_dir)
    shutil.copytree(stage_dir / "app", new_dir)

    if prev_dir.exists():
        shutil.rmtree(prev_dir)

    moved_old = False
    try:
        _rename_with_retry(rename_fn, app_dir, prev_dir)
        moved_old = True
        _rename_with_retry(rename_fn, new_dir, app_dir)
    except Exception as exc:
        rollback_error = None
        if moved_old and prev_dir.exists() and not app_dir.exists():
            try:
                _rename_with_retry(os.rename, prev_dir, app_dir)
            except OSError as rb_exc:
                rollback_error = rb_exc
                metrics.log_exception("updater rollback")
        if new_dir.exists():
            shutil.rmtree(new_dir, ignore_errors=True)
        if rollback_error is not None:
            raise UpdateError(
                f"Failed to swap application directory ({exc}) and rollback from {prev_dir} failed ({rollback_error})"
            ) from exc
        raise UpdateError(f"Failed to swap application directory: {exc}") from exc

    stage_bin = stage_dir / "bin"
    if bin_dir is not None and stage_bin.is_dir():
        bin_path = Path(bin_dir)
        try:
            if metrics.os_type() == "windows":
                for name in ("tailpulse.ps1", "tailpulse.cmd"):
                    src = stage_bin / name
                    if src.is_file():
                        _atomic_copy_file(src, bin_path / name)
            else:
                src = stage_bin / "tailpulse"
                if src.is_file():
                    _atomic_copy_file(src, bin_path / "tailpulse", mode=0o755)
        except OSError:
            metrics.log_exception("updater cli swap")


def schedule_restart(install_root=None, delay=1.0):
    """Spawn a detached helper that restarts the user service after the HTTP response flushes."""
    system = metrics.os_type()
    root_str = str(Path(install_root).resolve()) if install_root else ""
    if system == "linux":
        script = (
            "import subprocess, time; "
            f"time.sleep({float(delay)!r}); "
            "subprocess.run(['systemctl', '--user', 'restart', 'tailpulse'], check=False)"
        )
    elif system == "macos":
        uid = os.getuid() if hasattr(os, "getuid") else 0
        plist = str(Path.home() / "Library" / "LaunchAgents" / "io.tailpulse.agent.plist")
        script = (
            "import subprocess, time; "
            f"time.sleep({float(delay)!r}); "
            f"r = subprocess.run(['launchctl', 'kickstart', '-k', 'gui/{uid}/io.tailpulse.agent'], check=False); "
            "r.returncode != 0 and ("
            f"subprocess.run(['launchctl', 'unload', {plist!r}], check=False), "
            f"subprocess.run(['launchctl', 'load', '-w', {plist!r}], check=False))"
        )
    else:
        ps1 = str(Path(root_str) / "bin" / "tailpulse.ps1") if root_str else ""
        cmd = (
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1, "restart"]
            if ps1
            else ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "Restart-Service tailpulse"]
        )
        script = (
            "import subprocess, time; "
            f"time.sleep({float(delay)!r}); "
            f"subprocess.run({cmd!r}, check=False)"
        )

    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        base_flags = 0
        for attr in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
            base_flags |= getattr(subprocess, attr, 0)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            subprocess.Popen([sys.executable, "-c", script], creationflags=base_flags | breakaway, **kwargs)
            return
        except OSError:
            kwargs["creationflags"] = base_flags
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen([sys.executable, "-c", script], **kwargs)


class Updater:
    """Thread-safe release checker and verified self-updater for one Tailpulse instance."""

    def __init__(
        self,
        demo_mode=False,
        app_dir=None,
        repo=None,
        api_base=None,
        check_interval=None,
        restart_fn=None,
        allow_origins=None,
        current_version=None,
    ):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._started = False
        self.demo_mode = bool(demo_mode)
        self.app_dir = Path(app_dir).resolve() if app_dir else Path(__file__).resolve().parent
        self.repo = repo
        self.api_base = api_base
        self.check_interval = check_interval
        self._restart_fn = restart_fn or schedule_restart
        self._allow_origins = allow_origins
        self._current_version_override = current_version

        self._latest = None
        self._etag = None
        self._checked_at = None
        self._last_checked_mono = None
        self._state = "idle"
        self._error = None
        self._target_version = None
        self._started_at = None

    @property
    def current_version(self):
        return self._current_version_override or metrics.VERSION

    def _capabilities(self):
        web_ok = web_update_enabled(self.demo_mode)
        chk_ok = update_check_enabled(self.demo_mode)
        if self.demo_mode:
            return web_ok, chk_ok, False, None, None, "Demo mode"
        if not web_ok:
            return web_ok, chk_ok, False, None, None, "Disabled by TAILPULSE_WEB_UPDATE=0"
        can_update, root, bin_dir, reason = detect_install_layout(self.app_dir)
        return web_ok, chk_ok, can_update, root, bin_dir, reason

    def start(self):
        with self._lock:
            if self._started or not update_check_enabled(self.demo_mode):
                return
            self._started = True
        threading.Thread(target=self._check_loop, daemon=True).start()

    def stop(self):
        self._stop.set()

    def _check_loop(self):
        if self._stop.wait(STARTUP_CHECK_DELAY):
            return
        while not self._stop.is_set():
            try:
                self.check_now(force=False)
            except Exception:
                metrics.log_exception("update check")
            if self._stop.wait(configured_check_interval(self.check_interval)):
                return

    def status(self):
        web_ok, chk_ok, can_update, _, _, reason = self._capabilities()
        with self._lock:
            latest = dict(self._latest) if self._latest else None
            state = self._state
            error = self._error
            checked_at = self._checked_at
            target_version = self._target_version
            started_at = self._started_at

        latest_version = latest["version"] if latest else None
        update_available = bool(latest_version and is_newer(latest_version, self.current_version))
        return {
            "current_version": self.current_version,
            "latest_version": latest_version,
            "latest_tag": latest["tag"] if latest else None,
            "release_url": latest["url"] if latest else None,
            "published_at": latest["published_at"] if latest else None,
            "notes": latest["notes"] if latest else None,
            "update_available": update_available,
            "state": state,
            "error": error,
            "checked_at": checked_at,
            "check_enabled": chk_ok,
            "web_update_enabled": web_ok,
            "can_self_update": can_update,
            "self_update_reason": reason,
            "target_version": target_version,
            "started_at": started_at,
        }

    def check_now(self, force=False, min_interval=0.0):
        if self.demo_mode:
            return self.status()
        with self._lock:
            if self._state in ACTIVE_STATES or self._state == "checking":
                busy = True
            elif (
                min_interval > 0
                and self._last_checked_mono is not None
                and (time.monotonic() - self._last_checked_mono) < min_interval
            ):
                busy = True
            else:
                busy = False
                prev_state = self._state
                etag = None if force else self._etag
                self._state = "checking"
        if busy:
            return self.status()

        release = None
        err = None
        try:
            release = fetch_latest_release(
                repo=self.repo,
                api_base=self.api_base,
                etag=etag,
                allow_origins=self._allow_origins,
            )
        except Exception as exc:
            err = str(exc)
        finally:
            now_wall = time.time()
            now_mono = time.monotonic()
            with self._lock:
                self._checked_at = now_wall
                self._last_checked_mono = now_mono
                if err is not None:
                    self._error = err
                    if self._state == "checking":
                        self._state = prev_state if prev_state in ACTIVE_STATES else "idle"
                else:
                    self._error = None
                    if release is None:
                        self._latest = None
                        self._etag = None
                    elif not release.get("not_modified"):
                        self._latest = release
                        self._etag = release.get("etag")
                    if self._state == "checking":
                        self._state = "idle"
        return self.status()

    def _select_archive_asset(self, release):
        assets = release.get("assets") or {}
        tag = release["tag"]
        ext = "zip" if metrics.os_type() == "windows" else "tar.gz"
        archive_name = f"tailpulse-{tag}.{ext}"
        archive_url = assets.get(archive_name)
        sums_url = assets.get("SHA256SUMS.txt")
        if not archive_url or not sums_url:
            raise UpdateError(f"Release {tag} is missing verified {archive_name} or SHA256SUMS.txt assets")
        return archive_name, archive_url, sums_url

    def start_update(self):
        web_ok, _, can_update, install_root, bin_dir, reason = self._capabilities()
        if not web_ok:
            return 403, {**self.status(), "error": reason or "Web updates are disabled"}
        if not can_update:
            return 409, {**self.status(), "error": reason or "Self-update is not available"}

        with self._lock:
            already_active = self._state in ACTIVE_STATES
        if already_active:
            return 409, {**self.status(), "error": "An update is already in progress"}

        # Always refresh release metadata (ETag-backed) so stale caches don't skip new releases.
        self.check_now(force=False)
        with self._lock:
            already_active = self._state in ACTIVE_STATES
            cached = dict(self._latest) if self._latest else None
        if already_active:
            return 409, {**self.status(), "error": "An update is already in progress"}
        if cached is None:
            return 409, {**self.status(), "error": "No published release is available"}

        if not is_newer(cached["version"], self.current_version):
            with self._lock:
                self._state = "up_to_date"
                self._error = None
            return 200, self.status()

        try:
            archive_name, archive_url, sums_url = self._select_archive_asset(cached)
        except UpdateError as exc:
            return 409, {**self.status(), "error": str(exc)}

        with self._lock:
            if self._state in ACTIVE_STATES:
                already_active = True
            else:
                self._state = "downloading"
                self._error = None
                self._target_version = cached["version"]
                self._started_at = time.time()
        if already_active:
            return 409, {**self.status(), "error": "An update is already in progress"}

        worker = threading.Thread(
            target=self._run_update,
            args=(cached, archive_name, archive_url, sums_url, install_root, bin_dir),
            daemon=True,
        )
        worker.start()
        return 202, self.status()

    def _set_state(self, state, error=None):
        with self._lock:
            self._state = state
            self._error = error

    def _run_update(self, release, archive_name, archive_url, sums_url, install_root, bin_dir):
        tmp_dir = None
        try:
            tmp_dir = tempfile.mkdtemp(prefix="tailpulse-update-")
            tmp = Path(tmp_dir)
            archive_path = tmp / archive_name
            sums_path = tmp / "SHA256SUMS.txt"
            stage_dir = tmp / "stage"

            self._set_state("downloading")
            download_to_file(
                sums_url, sums_path, max_bytes=MAX_SUMS_BYTES, allow_origins=self._allow_origins,
            )
            download_to_file(
                archive_url, archive_path, max_bytes=MAX_ARCHIVE_BYTES, allow_origins=self._allow_origins,
            )

            self._set_state("verifying")
            sums = parse_sha256sums(sums_path.read_text(encoding="utf-8"))
            expected = sums.get(archive_name)
            if not expected:
                raise UpdateError(f"SHA256SUMS.txt does not list {archive_name}")
            verify_sha256(archive_path, expected)

            self._set_state("installing")
            if archive_name.endswith(".zip"):
                safe_extract_zip(archive_path, stage_dir)
            else:
                safe_extract_tar(archive_path, stage_dir)
            validate_extracted_app(stage_dir, expected_version=release["version"])
            atomic_swap(install_root, stage_dir, bin_dir=bin_dir)

            self._set_state("restarting")
            self._restart_fn(install_root)
        except Exception as exc:
            metrics.log_exception("self-update")
            self._set_state("error", str(exc))
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
