"""Regression tests for Phase 1 security fixes and bug fixes."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.domains.deploy import Deployer
from app.domains.observe import Observer
from app.domains.push import Pusher
from app.domains.repair import Repairer
from app.domains.updates import Updater
from app.store import Store


class _FakeProbe:
    def __init__(self, online: bool = True) -> None:
        self.state = type("State", (), {"online": online, "reason": "tcp open" if online else "tcp closed"})()
        self.connection_epoch = 1

    def require_online(self) -> None:
        if not self.state.online:
            raise RuntimeError("offline")


class _FakeAdb:
    def __init__(self, shell_map: dict[str, str] | None = None) -> None:
        self.shell_map = shell_map or {}
        self.calls: list[tuple[str, object]] = []

    async def server_alive(self) -> bool:
        return True

    async def get_state(self) -> str:
        return "device"

    async def shell(self, cmd: str, *, timeout: float | None = None) -> str:
        self.calls.append(("shell", cmd))
        for key, value in self.shell_map.items():
            if key in cmd:
                return value
        return ""

    async def run(self, args, *, timeout: float | None = None, serial: bool = True, check: bool = True) -> bytes:
        self.calls.append(("run", list(args)))
        return b"Success\n"


class Phase1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_store_kv_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                self.assertIsNone(await store.get_kv("sleep_at"))
                await store.set_kv("sleep_at", "23:30")
                self.assertEqual(await store.get_kv("sleep_at"), "23:30")
                await store.set_kv("sleep_at", "")
                self.assertEqual(await store.get_kv("sleep_at"), "")
            finally:
                await store.close()

    async def test_push_blocks_path_traversal_and_allows_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "secret.key"
            secret.write_text("private", encoding="utf-8")
            settings = Settings(data_dir=base / "data")
            settings.ensure_dirs()
            media_file = settings.media_dir / "clip.mp4"
            media_file.write_bytes(b"mp4")

            adb = _FakeAdb()
            pusher = Pusher(settings, adb, _FakeProbe(True))

            with self.assertRaises(ValueError):
                await pusher.push("video", str(secret))
            with self.assertRaises(ValueError):
                await pusher.push("video", "../secret.key")
            with self.assertRaises(ValueError):
                await pusher.push("video", "file:///etc/passwd")

            res = await pusher.push("video", str(media_file))
            self.assertEqual(res["playing"], "file:///sdcard/Download/tvagent/clip.mp4")

    async def test_deploy_is_disabled_exact_match_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp), arcadia_addr="")
            adb = _FakeAdb(
                {
                    "pm list packages -d": "package:com.android.packageinstaller.extra\n",
                }
            )
            deployer = Deployer(settings, adb, _FakeProbe(True))
            self.assertFalse(await deployer._is_disabled("com.android.packageinstaller"))

            adb.shell_map["pm list packages -d"] = "package:com.android.packageinstaller\n"
            self.assertTrue(await deployer._is_disabled("com.android.packageinstaller"))
            self.assertEqual(await deployer.disabled_verifiers(), ["com.android.packageinstaller"])

            repairer = Repairer(settings, adb, _FakeProbe(True), deployer)
            with patch.object(repairer, "_port_open", AsyncMock(return_value=True)):
                diag = await repairer.diagnose()
            self.assertFalse(diag["healthy"])
            self.assertEqual(diag["verifier_disabled"], ["com.android.packageinstaller"])

    async def test_observer_apps_reports_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            adb = _FakeAdb(
                {
                    "pm list packages -3": (
                        "@@ALL\npackage:com.a.app\npackage:com.b.app\n"
                        "@@DISABLED\npackage:com.b.app\n"
                    )
                }
            )
            observer = Observer(settings, adb, _FakeProbe(True))
            apps = await observer.apps()
            self.assertEqual(
                apps,
                [
                    {"package": "com.a.app", "disabled": False},
                    {"package": "com.b.app", "disabled": True},
                ],
            )

    async def test_updater_deletes_corrupt_partial_and_binds_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                adb = _FakeAdb()
                probe = _FakeProbe(True)
                updater = Updater(settings, adb, probe, store, Deployer(settings, adb, probe))
                source = {
                    "id": 7,
                    "package": "com.example.tv",
                    "kind": "url",
                    "latest_url": "https://example.com/app.apk",
                    "latest_version": "1.0.0",
                }
                stale_part, _ = updater._partial_paths(7, "https://example.com/app.apk", "0.9.0")
                stale_part.parent.mkdir(parents=True, exist_ok=True)
                stale_part.write_bytes(b"old-partial")

                class _FakeResp:
                    status_code = 200
                    headers = {"etag": '"abc"'}

                    def raise_for_status(self) -> None:
                        return None

                    async def aiter_bytes(self, _size: int):
                        yield b"<html>not an apk</html>"

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                class _FakeClient:
                    def __init__(self, *args, **kwargs) -> None:
                        pass

                    def stream(self, *args, **kwargs):
                        return _FakeResp()

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                with (
                    patch("app.domains.updates.httpx.AsyncClient", _FakeClient),
                    patch("app.domains.updates.read_apk_info", side_effect=ValueError("bad apk")),
                ):
                    with self.assertRaises(ValueError):
                        await updater._download(source)

                self.assertFalse(stale_part.exists())
                new_part, new_meta = updater._partial_paths(7, source["latest_url"], source["latest_version"])
                self.assertFalse(new_part.exists())
                self.assertFalse(new_meta.exists())
            finally:
                await store.close()


if __name__ == "__main__":
    unittest.main()
