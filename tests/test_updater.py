"""Unit and integration tests for app.updater."""
import hashlib
import io
import json
import os
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app import updater


def make_release_files(version="1.1.0", bad_python=False):
    """Return relative file paths -> bytes for a valid tailpulse release tree."""
    return {
        "app/metrics.py": f'VERSION = "{version}"\n'.encode("utf-8"),
        "app/server.py": (b"def broken(:\n" if bad_python else b'"""server"""\n'),
        "app/hub.py": b'"""hub"""\n',
        "app/updater.py": b'"""updater"""\n',
        "app/web/index.html": b"<!doctype html><title>tailpulse</title>\n",
        "bin/tailpulse": b"#!/usr/bin/env bash\necho ok\n",
        "bin/tailpulse.ps1": b"Write-Host ok\n",
        "bin/tailpulse.cmd": b"@echo off\n",
    }


def build_tar_gz(path, files, prefix="tailpulse-v1.1.0"):
    with tarfile.open(path, "w:gz") as tf:
        for rel, content in files.items():
            name = f"{prefix}/{rel}" if prefix else rel
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))


def build_zip(path, files, prefix="tailpulse-v1.1.0"):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            name = f"{prefix}/{rel}" if prefix else rel
            zf.writestr(name, content)


class MockReleaseServer:
    """Local HTTP server mimicking GitHub Releases API + asset downloads."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                entry = outer.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if callable(entry):
                    status, body, headers = entry(self.headers)
                else:
                    status, body, headers = entry
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    @property
    def allow_origins(self):
        return frozenset({("http", f"127.0.0.1:{self.server.server_port}")})

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


class SemVerTests(unittest.TestCase):
    def test_parse_and_compare_semver(self):
        self.assertEqual(updater.parse_semver("1.0.2"), (1, 0, 2))
        self.assertEqual(updater.parse_semver("v1.10.0"), (1, 10, 0))
        self.assertIsNone(updater.parse_semver("1.0.0-rc.1"))
        self.assertIsNone(updater.parse_semver("1.0"))
        self.assertIsNone(updater.parse_semver("01.0.0"))
        self.assertIsNone(updater.parse_semver("main"))
        self.assertIsNone(updater.parse_semver(None))

        self.assertTrue(updater.is_newer("1.0.3", "1.0.2"))
        self.assertTrue(updater.is_newer("v1.1.0", "1.0.9"))
        self.assertTrue(updater.is_newer("2.0.0", "1.99.99"))
        self.assertFalse(updater.is_newer("1.0.2", "1.0.2"))
        self.assertFalse(updater.is_newer("1.0.1", "1.0.2"))
        self.assertFalse(updater.is_newer("1.1.0-beta.1", "1.0.2"))


class VerificationAndExtractionTests(unittest.TestCase):
    def test_parse_sha256sums_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "tailpulse-v1.1.0.tar.gz"
            sample.write_bytes(b"hello release")
            digest = hashlib.sha256(b"hello release").hexdigest()
            sums = updater.parse_sha256sums(
                f"{digest}  ./tailpulse-v1.1.0.tar.gz\n"
                f"{'0' * 64} *tailpulse-v1.1.0.zip\n"
            )
            self.assertEqual(sums["tailpulse-v1.1.0.tar.gz"], digest)
            self.assertEqual(sums["tailpulse-v1.1.0.zip"], "0" * 64)
            self.assertTrue(updater.verify_sha256(sample, digest))
            with self.assertRaises(updater.UpdateError):
                updater.verify_sha256(sample, "f" * 64)

    def test_safe_extract_tar_blocks_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            traversal = tmp_path / "traversal.tar.gz"
            with tarfile.open(traversal, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = 3
                tf.addfile(info, io.BytesIO(b"bad"))
            with self.assertRaises(updater.UpdateError):
                updater.safe_extract_tar(traversal, tmp_path / "out1")

            symlink = tmp_path / "symlink.tar.gz"
            with tarfile.open(symlink, "w:gz") as tf:
                info = tarfile.TarInfo(name="tailpulse-v1.1.0/app/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            with self.assertRaises(updater.UpdateError):
                updater.safe_extract_tar(symlink, tmp_path / "out2")

    def test_safe_extract_zip_blocks_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            traversal = tmp_path / "traversal.zip"
            with zipfile.ZipFile(traversal, "w") as zf:
                zf.writestr("../escape.txt", b"bad")
            with self.assertRaises(updater.UpdateError):
                updater.safe_extract_zip(traversal, tmp_path / "out1")

            symlink = tmp_path / "symlink.zip"
            with zipfile.ZipFile(symlink, "w") as zf:
                info = zipfile.ZipInfo("tailpulse-v1.1.0/app/link")
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, "/etc/passwd")
            with self.assertRaises(updater.UpdateError):
                updater.safe_extract_zip(symlink, tmp_path / "out2")

    def test_validate_extracted_app_checks_syntax_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good_tar = tmp_path / "good.tar.gz"
            build_tar_gz(good_tar, make_release_files("1.1.0"))
            updater.safe_extract_tar(good_tar, tmp_path / "good")
            self.assertEqual(updater.validate_extracted_app(tmp_path / "good", "1.1.0"), "1.1.0")
            with self.assertRaises(updater.UpdateError):
                updater.validate_extracted_app(tmp_path / "good", "1.2.0")

            bad_tar = tmp_path / "bad.tar.gz"
            build_tar_gz(bad_tar, make_release_files("1.1.0", bad_python=True))
            updater.safe_extract_tar(bad_tar, tmp_path / "bad")
            with self.assertRaises(updater.UpdateError):
                updater.validate_extracted_app(tmp_path / "bad", "1.1.0")

    def test_atomic_swap_and_rollback_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            bin_dir = Path(tmp) / "bin"
            (root / "app").mkdir(parents=True)
            (root / "app" / "metrics.py").write_text('VERSION = "1.0.2"\n', encoding="utf-8")
            bin_dir.mkdir()
            (bin_dir / "tailpulse").write_text("old-cli\n", encoding="utf-8")

            stage = Path(tmp) / "stage"
            for rel, content in make_release_files("1.1.0").items():
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

            # Simulate failure on second rename (swapping app.new -> app): must roll back app.prev -> app.
            calls = []

            def failing_rename(src, dst):
                calls.append((Path(src).name, Path(dst).name))
                if len(calls) == 2:
                    raise OSError("disk full")
                os.rename(src, dst)

            with self.assertRaises(updater.UpdateError):
                updater.atomic_swap(root, stage, bin_dir=bin_dir, rename_fn=failing_rename)
            self.assertIn('1.0.2', (root / "app" / "metrics.py").read_text(encoding="utf-8"))
            self.assertFalse((root / "app.new").exists())

            # Successful swap replaces app/, saves app.prev/, and updates platform CLI scripts.
            updater.atomic_swap(root, stage, bin_dir=bin_dir)
            self.assertIn('1.1.0', (root / "app" / "metrics.py").read_text(encoding="utf-8"))
            self.assertIn('1.0.2', (root / "app.prev" / "metrics.py").read_text(encoding="utf-8"))
            if updater.metrics.os_type() == "windows":
                self.assertIn("Write-Host ok", (bin_dir / "tailpulse.ps1").read_text(encoding="utf-8"))
                self.assertIn("@echo off", (bin_dir / "tailpulse.cmd").read_text(encoding="utf-8"))
            else:
                self.assertIn("echo ok", (bin_dir / "tailpulse").read_text(encoding="utf-8"))


class UpdaterLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.mock_server = MockReleaseServer()
        self.addCleanup(self.mock_server.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.install_root = (Path(self.tmp.name).resolve() / "tailpulse")
        self.app_dir = self.install_root / "app"
        for rel, content in make_release_files("1.0.2").items():
            if rel.startswith("app/"):
                dest = self.install_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

    def _publish_release(self, tag="v1.1.0", version="1.1.0", tamper_checksum=False, prerelease=False):
        tar_path = Path(self.tmp.name) / f"tailpulse-{tag}.tar.gz"
        zip_path = Path(self.tmp.name) / f"tailpulse-{tag}.zip"
        build_tar_gz(tar_path, make_release_files(version), prefix=f"tailpulse-{tag}")
        build_zip(zip_path, make_release_files(version), prefix=f"tailpulse-{tag}")
        tar_bytes = tar_path.read_bytes()
        zip_bytes = zip_path.read_bytes()
        tar_sha = "0" * 64 if tamper_checksum else hashlib.sha256(tar_bytes).hexdigest()
        zip_sha = "0" * 64 if tamper_checksum else hashlib.sha256(zip_bytes).hexdigest()
        sums_bytes = (
            f"{tar_sha}  tailpulse-{tag}.tar.gz\n"
            f"{zip_sha}  tailpulse-{tag}.zip\n"
        ).encode("utf-8")

        base = self.mock_server.base_url
        self.mock_server.routes[f"/download/{tag}/tailpulse-{tag}.tar.gz"] = (200, tar_bytes, {})
        self.mock_server.routes[f"/download/{tag}/tailpulse-{tag}.zip"] = (200, zip_bytes, {})
        self.mock_server.routes[f"/download/{tag}/SHA256SUMS.txt"] = (200, sums_bytes, {})

        release_payload = json.dumps({
            "tag_name": tag,
            "draft": False,
            "prerelease": prerelease,
            "html_url": f"https://github.com/SandunRathsara/tailpulse/releases/tag/{tag}",
            "published_at": "2026-12-30T10:00:00Z",
            "body": "Release notes for " + tag,
            "assets": [
                {"name": f"tailpulse-{tag}.tar.gz", "browser_download_url": f"{base}/download/{tag}/tailpulse-{tag}.tar.gz"},
                {"name": f"tailpulse-{tag}.zip", "browser_download_url": f"{base}/download/{tag}/tailpulse-{tag}.zip"},
                {"name": "SHA256SUMS.txt", "browser_download_url": f"{base}/download/{tag}/SHA256SUMS.txt"},
            ],
        }).encode("utf-8")

        def handle_latest(headers):
            if headers.get("If-None-Match") == '"etag-1"':
                return 304, b"", {"ETag": '"etag-1"'}
            return 200, release_payload, {"Content-Type": "application/json", "ETag": '"etag-1"'}

        self.mock_server.routes["/repos/SandunRathsara/tailpulse/releases/latest"] = handle_latest

    def _wait_terminal(self, u, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = u.status()
            if st["state"] in ("restarting", "error", "up_to_date"):
                return st
            time.sleep(0.02)
        self.fail(f"Timed out waiting for updater; last status={u.status()}")

    def test_check_etag_and_successful_self_update(self):
        self._publish_release("v1.1.0", "1.1.0")
        restarted = []
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            restart_fn=lambda root: restarted.append(root),
            current_version="1.0.2",
        )
        st = u.check_now()
        self.assertTrue(st["update_available"])
        self.assertEqual(st["latest_version"], "1.1.0")
        self.assertTrue(st["can_self_update"])

        # Second check sends If-None-Match and keeps cached release.
        st2 = u.check_now()
        self.assertTrue(st2["update_available"])
        self.assertEqual(self.mock_server.requests[-1][1].get("If-None-Match"), '"etag-1"')

        code, body = u.start_update()
        self.assertEqual(code, 202)
        final = self._wait_terminal(u)
        self.assertEqual(final["state"], "restarting")
        self.assertIsNone(final["error"])
        self.assertEqual(restarted, [self.install_root])
        self.assertIn('VERSION = "1.1.0"', (self.app_dir / "metrics.py").read_text(encoding="utf-8"))
        self.assertIn('VERSION = "1.0.2"', (self.install_root / "app.prev" / "metrics.py").read_text(encoding="utf-8"))

    def test_checksum_mismatch_aborts_without_modifying_install(self):
        self._publish_release("v1.1.0", "1.1.0", tamper_checksum=True)
        restarted = []
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            restart_fn=lambda root: restarted.append(root),
            current_version="1.0.2",
        )
        code, _ = u.start_update()
        self.assertEqual(code, 202)
        final = self._wait_terminal(u)
        self.assertEqual(final["state"], "error")
        self.assertIn("checksum", final["error"].lower())
        self.assertEqual(restarted, [])
        self.assertIn('VERSION = "1.0.2"', (self.app_dir / "metrics.py").read_text(encoding="utf-8"))

    def test_git_checkout_and_env_disable_block_self_update(self):
        (self.install_root / ".git").mkdir()
        u_git = updater.Updater(app_dir=self.app_dir, current_version="1.0.2")
        st = u_git.status()
        self.assertFalse(st["can_self_update"])
        self.assertIn("git checkout", st["self_update_reason"].lower())
        code, _ = u_git.start_update()
        self.assertEqual(code, 409)

        (self.install_root / ".git").rmdir()
        with patch.dict(os.environ, {"TAILPULSE_WEB_UPDATE": "0", "TAILPULSE_UPDATE_CHECK": "0"}):
            u_disabled = updater.Updater(app_dir=self.app_dir, current_version="1.0.2")
            st = u_disabled.status()
            self.assertFalse(st["web_update_enabled"])
            self.assertFalse(st["check_enabled"])
            self.assertFalse(st["can_self_update"])
            code, body = u_disabled.start_update()
            self.assertEqual(code, 403)
            self.assertIn("TAILPULSE_WEB_UPDATE=0", body["error"])

    def test_concurrent_calls_while_updating_do_not_deadlock(self):
        self._publish_release("v1.1.0", "1.1.0")
        started = threading.Event()
        release_download = threading.Event()
        orig_download = updater.download_to_file

        def slow_download(*args, **kwargs):
            started.set()
            release_download.wait(5)
            return orig_download(*args, **kwargs)

        restarted = []
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            restart_fn=lambda root: restarted.append(root),
            current_version="1.0.2",
        )
        with patch.object(updater, "download_to_file", side_effect=slow_download):
            code, _ = u.start_update()
            self.assertEqual(code, 202)
            self.assertTrue(started.wait(3))
            # Regression for H1 + H2: concurrent start_update / check_now must not deadlock and must keep error text.
            code2, body2 = u.start_update()
            self.assertEqual(code2, 409)
            self.assertIn("already in progress", body2["error"].lower())
            st = u.check_now(force=True)
            self.assertEqual(st["state"], "downloading")
            release_download.set()
            final = self._wait_terminal(u)
            self.assertEqual(final["state"], "restarting")

    def test_start_update_refreshes_stale_cache(self):
        # Regression for H3: cached v1.0.2 must refresh to v1.1.0 before deciding up_to_date.
        self._publish_release("v1.1.0", "1.1.0")
        restarted = []
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            restart_fn=lambda root: restarted.append(root),
            current_version="1.0.2",
        )
        u._latest = {"tag": "v1.0.2", "version": "1.0.2", "url": "", "published_at": None, "notes": "", "assets": {}}
        code, _ = u.start_update()
        self.assertEqual(code, 202)
        final = self._wait_terminal(u)
        self.assertEqual(final["state"], "restarting")
        self.assertEqual(restarted, [self.install_root])

    def test_manual_refresh_throttled_and_http_exception_clears_checking(self):
        # Regression for M9 + L1.
        self._publish_release("v1.1.0", "1.1.0")
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            current_version="1.0.2",
        )
        u.check_now(force=False, min_interval=30.0)
        count_after_first = len(self.mock_server.requests)
        u.check_now(force=False, min_interval=30.0)
        self.assertEqual(len(self.mock_server.requests), count_after_first)

        with patch.object(updater, "fetch_latest_release", side_effect=updater.http.client.IncompleteRead(b"")):
            st = u.check_now(force=False, min_interval=0.0)
        self.assertEqual(st["state"], "idle")
        self.assertTrue(st["error"])

    def test_mkdtemp_failure_sets_error_state(self):
        # Regression for L2.
        self._publish_release("v1.1.0", "1.1.0")
        u = updater.Updater(
            app_dir=self.app_dir,
            api_base=self.mock_server.base_url,
            allow_origins=self.mock_server.allow_origins,
            current_version="1.0.2",
        )
        with patch.object(updater.tempfile, "mkdtemp", side_effect=OSError("no space left")):
            code, _ = u.start_update()
            self.assertEqual(code, 202)
            final = self._wait_terminal(u)
        self.assertEqual(final["state"], "error")
        self.assertIn("no space", final["error"])

    def test_windows_restart_handles_apostrophe_path(self):
        # Regression for M2.
        with patch.object(updater.metrics, "os_type", return_value="windows"), patch.object(
            updater.subprocess, "Popen",
        ) as popen:
            updater.schedule_restart(Path("/tmp/O'Brien/tailpulse"), delay=0.5)
        popen.assert_called_once()
        script = popen.call_args[0][0][2]
        self.assertIn("-File", script)
        self.assertIn("O'Brien", script)
        self.assertIn("'restart'", script)

    def test_atomic_swap_retries_transient_permission_error(self):
        # Regression for M4.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            (root / "app").mkdir(parents=True)
            (root / "app" / "metrics.py").write_text('VERSION = "1.0.2"\n', encoding="utf-8")
            stage = Path(tmp) / "stage"
            for rel, content in make_release_files("1.1.0").items():
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

            attempts = {"n": 0}

            def flaky_rename(src, dst):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise PermissionError("brief AV lock")
                os.rename(src, dst)

            with patch.object(updater.time, "sleep"):
                updater.atomic_swap(root, stage, rename_fn=flaky_rename)
            self.assertIn('1.1.0', (root / "app" / "metrics.py").read_text(encoding="utf-8"))

    def test_redirect_to_untrusted_host_is_blocked(self):
        self.mock_server.routes["/redirect"] = (302, b"", {"Location": "https://evil.example.com/payload.tar.gz"})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.UpdateError):
                updater.download_to_file(
                    f"{self.mock_server.base_url}/redirect",
                    Path(tmp) / "out.tar.gz",
                    allow_origins=self.mock_server.allow_origins,
                )


if __name__ == "__main__":
    unittest.main()
