"""Comprehensive regression tests covering Store, Deployer, Updater, Snapshots, Control, Notifier and HTTP API."""

from __future__ import annotations

import asyncio
import io
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import __version__
from app.adblink.errors import (
    AdbError,
    AdbServerDown,
    AdbTimeout,
    CommandForbidden,
    DeviceOffline,
)
from app.api import Ctx
from app.config import Settings
from app.domains.apps import AppManager
from app.domains.control import KEYCODES, Controller
from app.domains.deploy import Deployer, explain_install_error
from app.domains.observe import Labels, LogcatPump, Observer, _extract_icon
from app.domains.push import Pusher
from app.domains.repair import Repairer
from app.domains.snapshot import SnapshotManager, diff_snapshot_data
from app.domains.updates import Updater, subscription_has_update
from app.main import app as fastapi_app
from app.notify import Notifier
from app.store import Store


class _FakeState:
    def __init__(self, online: bool = True, reason: str = "tcp open") -> None:
        self.online = online
        self.adb_state = "device" if online else "unknown"
        self.reason = reason

    def as_dict(self) -> dict:
        return {"online": self.online, "adb_state": self.adb_state, "reason": self.reason}


class _MockProbe:
    def __init__(self, online: bool = True) -> None:
        self.state = _FakeState(online=online, reason="tcp open" if online else "tcp closed")
        self.connection_epoch = 1
        self.events: list[dict] = []

    def require_online(self) -> None:
        if not self.state.online:
            raise DeviceOffline("TV offline")

    def publish(self, payload: dict) -> None:
        self.events.append(payload)

    async def refresh_now(self):
        return self.state


class _ScriptedAdb:
    def __init__(self) -> None:
        self.shell_calls: list[str] = []
        self.run_calls: list[list[str]] = []
        self.shell_handler = None
        self.run_handler = None

    async def server_alive(self) -> bool:
        return True

    async def get_state(self) -> str:
        return "device"

    async def shell(self, command: str, *, timeout: float | None = None) -> str:
        self.shell_calls.append(command)
        if self.shell_handler:
            return await self.shell_handler(command)
        return ""

    async def run(
        self, args, *, timeout: float | None = None, serial: bool = True, check: bool = True
    ) -> bytes:
        cmd = list(args)
        self.run_calls.append(cmd)
        if self.run_handler:
            return await self.run_handler(cmd)
        return b"Success\n"


class StoreMigrationAndLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_migration_from_legacy_schema_and_recover_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            # Seed a legacy database lacking newer columns and tables.
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    error TEXT
                );
                CREATE TABLE sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    package TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    spec TEXT NOT NULL,
                    asset_pattern TEXT,
                    version_regex TEXT,
                    include_prerelease INTEGER NOT NULL DEFAULT 0,
                    auto_install INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    latest_version TEXT,
                    latest_url TEXT,
                    latest_asset TEXT,
                    checked_at REAL,
                    last_error TEXT,
                    created_at REAL NOT NULL
                );
                CREATE TABLE transfers (
                    source_id INTEGER PRIMARY KEY,
                    version TEXT NOT NULL,
                    url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    requested INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                INSERT INTO jobs(kind, payload, status, attempts, created_at, updated_at)
                VALUES ('install', '{"path":"/x.apk"}', 'running', 1, 1.0, 1.0);
                """
            )
            conn.commit()
            conn.close()

            # First open migrates; second open must remain idempotent.
            store = Store(db_path)
            await store.open()
            await store.recover_running()
            jobs = await store.list_jobs()
            self.assertEqual(jobs[0]["status"], "pending")
            await store.set_kv("sleep_at", "22:45")
            snap_id = await store.add_snapshot("baseline", {"home": "a.b/.Main"})
            self.assertGreater(snap_id, 0)
            await store.close()

            store2 = Store(db_path)
            await store2.open()
            try:
                self.assertEqual(await store2.get_kv("sleep_at"), "22:45")
                snap = await store2.get_snapshot(snap_id)
                self.assertEqual(snap["data"]["home"], "a.b/.Main")
            finally:
                await store2.close()


class DeployerAndErrorHintTests(unittest.IsolatedAsyncioTestCase):
    def test_install_error_code_explanations(self) -> None:
        self.assertIn("签名不一致", explain_install_error("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]"))
        self.assertIn("降级", explain_install_error("Failure [INSTALL_FAILED_VERSION_DOWNGRADE]"))
        self.assertIn("架构", explain_install_error("Failure [INSTALL_FAILED_NO_MATCHING_ABIS]"))
        self.assertIn("存储空间不足", explain_install_error("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]"))
        self.assertIn("TCL", explain_install_error("Failure [INSTALL_FAILED_VERIFICATION_FAILURE]"))

    async def test_install_restores_verifier_on_failure(self) -> None:
        adb = _ScriptedAdb()

        async def handle_shell(cmd: str) -> str:
            if cmd == "pm list packages":
                return "package:com.android.packageinstaller\n"
            if cmd == "pm list packages -d":
                return ""
            return ""

        async def handle_run(args: list[str]) -> bytes:
            return b"Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]\n"

        adb.shell_handler = handle_shell
        adb.run_handler = handle_run

        deployer = Deployer(Settings(), adb, _MockProbe(True))
        with self.assertRaises(RuntimeError) as cm:
            await deployer.install(Path("/tmp/test.apk"))
        self.assertIn("签名不一致", str(cm.exception))
        self.assertTrue(any("pm disable-user com.android.packageinstaller" in c for c in adb.shell_calls))
        self.assertTrue(any("pm enable com.android.packageinstaller" in c for c in adb.shell_calls))
        self.assertFalse(deployer.installing)

    async def test_install_surfaces_degraded_warning_when_restore_fails(self) -> None:
        adb = _ScriptedAdb()

        async def handle_shell(cmd: str) -> str:
            if cmd == "pm list packages":
                return "package:com.android.packageinstaller\n"
            if cmd == "pm list packages -d":
                return ""
            if cmd.startswith("pm enable"):
                raise AdbTimeout("enable timed out")
            return ""

        adb.shell_handler = handle_shell
        deployer = Deployer(Settings(), adb, _MockProbe(True))
        res = await deployer.install(Path("/tmp/ok.apk"))
        self.assertTrue(res["ok"])
        self.assertTrue(res["degraded"])
        self.assertIn("installer left disabled", res["warning"])


class UpdaterLogicTests(unittest.TestCase):
    def test_subscription_has_update_cases(self) -> None:
        gh_source = {
            "kind": "github",
            "installed_tag": "1.2a",
            "tag_device_version": "1.2",
        }
        self.assertTrue(subscription_has_update(gh_source, "1.2b", "1.2", {}))
        self.assertFalse(subscription_has_update(gh_source, "1.2a", "1.2", {}))
        url_source = {"kind": "url", "installed_tag": None, "tag_device_version": None}
        self.assertTrue(subscription_has_update(url_source, "etag-1", "1.0.0", {"apk_version": "1.1.0"}))
        self.assertFalse(subscription_has_update(url_source, "etag-1", "1.1.0", {"apk_version": "1.1.0"}))


class ControlAppsSnapshotAndNotifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_tap_volume_and_adb_keyboard(self) -> None:
        self.assertEqual(KEYCODES["tv_input"], 178)
        self.assertEqual(KEYCODES["settings"], 176)
        self.assertEqual(KEYCODES["rewind"], 89)
        self.assertEqual(KEYCODES["fast_forward"], 90)

        adb = _ScriptedAdb()
        has_kb = False

        async def handle_shell(cmd: str) -> str:
            if "com.android.adbkeyboard" in cmd:
                return "package:com.android.adbkeyboard\n" if has_kb else ""
            if "dumpsys audio" in cmd:
                return "- STREAM_MUSIC:\n   Min: 0\n   Max: 30\n   streamVolume:12\n"
            return ""

        adb.shell_handler = handle_shell
        probe = _MockProbe(True)
        ctrl = Controller(Settings(), adb, probe)

        await ctrl.tap(960, 540)
        self.assertIn("input tap 960 540", adb.shell_calls)
        with self.assertRaises(ValueError):
            await ctrl.tap(-1, 10)

        vol_res = await ctrl.set_volume(20)
        self.assertEqual(vol_res["max"], 30)
        self.assertIn("cmd media_session volume --stream 3 --set 20", adb.shell_calls)
        with self.assertRaises(ValueError):
            await ctrl.set_volume(31)

        # Verify Observer snapshot parses volume_max as well.
        observer = Observer(Settings(), adb, probe)
        with patch.object(
            adb,
            "shell",
            AsyncMock(
                return_value="@@AUDIO\n- STREAM_MUSIC:\n   Min: 0\n   Max: 25\n   streamVolume:8\n@@WAKE\nmWakefulness=Awake\n@@END\n"
            ),
        ):
            snap = await observer.snapshot()
        self.assertEqual(snap["volume"], 8)
        self.assertEqual(snap["volume_max"], 25)

        # Without ADBKeyboard, CJK text is rejected.
        with self.assertRaises(ValueError):
            await ctrl.text("你好")

        # When ADBKeyboard is present on a new connection epoch, broadcast B64 is used.
        has_kb = True
        probe.connection_epoch += 1
        res = await ctrl.text("你好")
        self.assertEqual(res["method"], "adb_keyboard")
        self.assertTrue(any("ADB_INPUT_B64" in c for c in adb.shell_calls))

    async def test_icon_extraction_and_uninstall_cleanup_and_force_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            apk = Path(tmp) / "demo.apk"
            buf = io.BytesIO()
            Image.new("RGBA", (256, 256), (93, 202, 165, 255)).save(buf, "PNG")
            with zipfile.ZipFile(apk, "w") as zf:
                zf.writestr("res/mipmap-xxhdpi-v4/ic_launcher.png", buf.getvalue())

            icon_out = settings.icons_dir / "com.demo.app.png"
            ok = _extract_icon(apk, ["res/mipmap-xxhdpi-v4/ic_launcher.png"], icon_out)
            self.assertTrue(ok)
            self.assertTrue(icon_out.is_file())
            with Image.open(icon_out) as im:
                self.assertLessEqual(im.width, 96)
                self.assertLessEqual(im.height, 96)

            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                adb = _ScriptedAdb()

                async def handle_shell(cmd: str) -> str:
                    if cmd == "pm list packages -3":
                        return "package:com.demo.app\n"
                    return ""

                adb.shell_handler = handle_shell
                mgr = AppManager(settings, adb, _MockProbe(True), store)
                fs = await mgr.force_stop("com.demo.app")
                self.assertTrue(fs["ok"])
                self.assertTrue(any("am force-stop com.demo.app" in " ".join(c) for c in adb.run_calls))

                un = await mgr.uninstall("com.demo.app")
                self.assertTrue(un["ok"])
                self.assertFalse(icon_out.exists())
            finally:
                await store.close()

    async def test_snapshot_capture_diff_and_selective_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                await store.add_source("app.orchard.tv", "github", "pengchujin/aerial-tv")
                adb = _ScriptedAdb()

                async def handle_shell(cmd: str) -> str:
                    if "@@HOME" in cmd:
                        return (
                            "@@HOME\napp.orchard.tv/app.orchard.tv.MainActivity\n"
                            "@@APPS3\npackage:app.orchard.tv\npackage:com.demo.tv\n"
                            "@@DISABLED3\npackage:com.demo.tv\n"
                            "@@SET_0\napp.orchard.tv/.Dream\n"
                            "@@SET_4\n180\n"
                            "@@END\n"
                        )
                    if cmd.startswith("appops get"):
                        return "SYSTEM_ALERT_WINDOW: allow\nWRITE_SETTINGS: allow\n"
                    if "@@ALL" in cmd:
                        return "@@ALL\npackage:app.orchard.tv\npackage:com.demo.tv\n@@DIS\n"
                    return ""

                adb.shell_handler = handle_shell
                probe = _MockProbe(True)
                deployer = Deployer(settings, adb, probe)
                snaps = SnapshotManager(settings, adb, probe, store, deployer)

                created = await snaps.create("pre-change")
                snap_id = created["id"]
                self.assertEqual(created["data"]["home"], "app.orchard.tv/app.orchard.tv.MainActivity")
                self.assertEqual(created["data"]["apps_disabled"], ["com.demo.tv"])
                self.assertEqual(created["data"]["settings"]["system:screen_brightness"], "180")

                diff = diff_snapshot_data(
                    created["data"],
                    {
                        **created["data"],
                        "home": "com.tcl.cyberui/.Home",
                        "apps_disabled": [],
                        "settings": {**created["data"]["settings"], "system:screen_brightness": "255"},
                    },
                )
                self.assertTrue(diff["home"]["changed"])
                self.assertEqual(diff["apps_disabled"]["to_disable"], ["com.demo.tv"])
                self.assertTrue(diff["settings"]["changed"])

                restored = await snaps.restore(snap_id, ["home", "apps_disabled", "settings"])
                self.assertEqual(restored["sections"], ["home", "apps_disabled", "settings"])
                joined_runs = "\n".join(" ".join(c) for c in adb.run_calls)
                self.assertIn("set-home-activity", joined_runs)
                self.assertIn("pm disable-user --user 0 com.demo.tv", joined_runs)
                self.assertIn("settings put system screen_brightness 180", joined_runs)

                # Restoring a newly added source with enabled=False must preserve enabled=0.
                disabled_snap = await store.add_snapshot(
                    "disabled-source",
                    {
                        "sources": [
                            {
                                "package": "com.disabled.app",
                                "kind": "github",
                                "spec": "owner/repo",
                                "enabled": False,
                            }
                        ]
                    },
                )
                await snaps.restore(disabled_snap, ["sources"])
                all_sources = await store.list_sources()
                restored_src = next(s for s in all_sources if s["package"] == "com.disabled.app")
                self.assertEqual(restored_src["enabled"], 0)
            finally:
                await store.close()

    async def test_notifier_retry_after_failure_and_diagnose_probe_race(self) -> None:
        settings = Settings(webhook_url="https://hooks.example.com/tv", arcadia_addr="127.0.0.1:5678")
        notifier = Notifier(settings)
        mock_http = AsyncMock()
        mock_ok = AsyncMock()
        mock_ok.raise_for_status = lambda: None
        # First delivery fails transiently; second succeeds; third is deduplicated.
        mock_http.post = AsyncMock(side_effect=[httpx.ConnectError("boom"), mock_ok, mock_ok])
        notifier._client = mock_http

        first = await notifier.notify("verifier.disabled", "t", "m", dedupe_key="k1")
        second = await notifier.notify("verifier.disabled", "t", "m", dedupe_key="k1")
        third = await notifier.notify("verifier.disabled", "t", "m", dedupe_key="k1")
        self.assertFalse(first)
        self.assertTrue(second)
        self.assertFalse(third)
        self.assertEqual(mock_http.post.await_count, 2)

        # Even if background Probe still reports offline, diagnose() must check verifier cleanly.
        adb = _ScriptedAdb()
        offline_probe = _MockProbe(online=False)
        deployer = Deployer(settings, adb, offline_probe)
        repairer = Repairer(settings, adb, offline_probe, deployer)
        with patch.object(repairer, "_tcp_open", AsyncMock(side_effect=[True, False])):
            diag = await repairer.diagnose()
        arcadia = next(c for c in diag["checks"] if c["key"] == "arcadia")
        verifier = next(c for c in diag["checks"] if c["key"] == "verifier")
        self.assertFalse(arcadia["ok"])
        self.assertTrue(verifier["ok"])
        self.assertEqual(verifier["detail"], "已启用")


class ApiSurfaceAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.settings = Settings(
            data_dir=base / "data",
            api_token="secret-token-123",
            max_upload_mb=1,
            arcadia_addr="",
        )
        self.settings.ensure_dirs()
        self.store = Store(self.settings.data_dir / "state.db")
        await self.store.open()
        self.adb = _ScriptedAdb()
        self.probe = _MockProbe(True)
        self.notifier = Notifier(self.settings)
        self.deployer = Deployer(self.settings, self.adb, self.probe)
        self.ctx = Ctx(
            settings=self.settings,
            adb=self.adb,
            probe=self.probe,
            observer=Observer(self.settings, self.adb, self.probe),
            controller=Controller(self.settings, self.adb, self.probe),
            deployer=self.deployer,
            pusher=Pusher(self.settings, self.adb, self.probe),
            logcat=LogcatPump(self.settings, self.adb, self.probe),
            labels=Labels(self.settings, self.adb, self.probe, self.store),
            updater=Updater(self.settings, self.adb, self.probe, self.store, self.deployer, self.notifier),
            repairer=Repairer(self.settings, self.adb, self.probe, self.deployer, self.notifier),
            apps=AppManager(self.settings, self.adb, self.probe, self.store),
            snapshots=SnapshotManager(self.settings, self.adb, self.probe, self.store, self.deployer),
            notifier=self.notifier,
            store=self.store,
        )
        fastapi_app.state.ctx = self.ctx
        fastapi_app.state.queue_wakeup = asyncio.Event()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self.ctx.updater.stop()
        await self.notifier.close()
        await self.store.close()
        self._tmp.cleanup()

    async def test_auth_version_and_index_asset_sync(self) -> None:
        # /healthz and / do not require auth
        r_hz = await self.client.get("/healthz")
        self.assertEqual(r_hz.status_code, 200)

        r_idx = await self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        self.assertIn(f"/app.js?v={__version__}", r_idx.text)
        self.assertIn(f"/style.css?v={__version__}", r_idx.text)

        # Missing or wrong token returns 401
        self.assertEqual((await self.client.get("/api/health")).status_code, 401)
        self.assertEqual(
            (await self.client.get("/api/health", headers={"Authorization": "Bearer wrong"})).status_code,
            401,
        )
        # Valid bearer token passes
        r_ok = await self.client.get(
            "/api/health", headers={"Authorization": "Bearer secret-token-123"}
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["version"], __version__)

    async def test_exception_mapping_and_security_endpoints(self) -> None:
        auth = {"Authorization": "Bearer secret-token-123"}

        # SSRF blocked on POST /api/sources -> 400
        r_ssrf = await self.client.post(
            "/api/sources",
            headers=auth,
            json={"package": "com.example.tv", "kind": "json", "spec": "http://127.0.0.1:8666/api/health"},
        )
        self.assertEqual(r_ssrf.status_code, 400)

        # Invalid package blocked -> 400
        r_pkg = await self.client.post(
            "/api/sources",
            headers=auth,
            json={"package": "bad;reboot", "kind": "github", "spec": "a/b"},
        )
        self.assertEqual(r_pkg.status_code, 400)

        # Path traversal blocked on POST /api/push -> 400
        r_push = await self.client.post(
            "/api/push",
            headers=auth,
            json={"kind": "video", "src": "/etc/passwd"},
        )
        self.assertEqual(r_push.status_code, 400)

        # Unsupported kind=image -> 501
        r_img = await self.client.post(
            "/api/push",
            headers=auth,
            json={"kind": "image", "src": "https://example.com/a.png"},
        )
        self.assertEqual(r_img.status_code, 501)

        # Upload magic number check -> 400, size limit -> 413
        r_bad_apk = await self.client.post(
            "/api/install",
            headers=auth,
            files={"file": ("fake.apk", b"<html>not zip</html>", "application/octet-stream")},
        )
        self.assertEqual(r_bad_apk.status_code, 400)

        r_big_apk = await self.client.post(
            "/api/install",
            headers=auth,
            files={"file": ("big.apk", b"PK\x03\x04" + b"0" * (1024 * 1024 + 10), "application/octet-stream")},
        )
        self.assertEqual(r_big_apk.status_code, 413)

        # Exception handlers: DeviceOffline->503, AdbServerDown->503, AdbTimeout->504, CommandForbidden->400, AdbError->502
        for exc, expected in (
            (DeviceOffline("off"), 503),
            (AdbServerDown("down"), 503),
            (AdbTimeout("slow"), 504),
            (CommandForbidden("no"), 400),
            (AdbError("err"), 502),
        ):
            with patch.object(self.ctx.controller, "key", AsyncMock(side_effect=exc)):
                resp = await self.client.post("/api/key/home", headers=auth)
                self.assertEqual(resp.status_code, expected)

        # Schedule persists to kv
        r_sched = await self.client.put(
            "/api/schedule", headers=auth, json={"sleep_at": "23:15"}
        )
        self.assertEqual(r_sched.status_code, 200)
        self.assertEqual(await self.store.get_kv("sleep_at"), "23:15")

    async def test_events_history_enriches_legacy_jobs_and_records_updates(self) -> None:
        auth = {"Authorization": "Bearer secret-token-123"}
        # Legacy job.done event with only id + kind should be enriched from jobs table.
        jid = await self.store.enqueue(
            "install", {"path": "/data/uploads/a.apk", "name": "DemoApp_1.0.apk"}
        )
        await self.store.finish(jid, "done")
        await self.store.add_event("job.done", {"id": jid, "kind": "install"})

        # App label cache should also enrich update events lacking label.
        await self.store.upsert_app("org.demo.tv", "演示电视", "1.0")
        sid = await self.store.add_source(
            "org.demo.tv", "url", "https://example.com/demo.apk", auto_install=True
        )
        await self.store.record_check(
            sid, "2.0", "https://example.com/demo.apk", "demo.apk", None
        )
        with (
            patch.object(
                self.ctx.updater,
                "check",
                AsyncMock(
                    return_value={
                        "id": sid,
                        "package": "org.demo.tv",
                        "kind": "url",
                        "installed": "1.0",
                        "latest": "2.0",
                        "asset": "demo.apk",
                        "update_available": True,
                        "unknown": False,
                        "auto_install": True,
                        "error": None,
                    }
                ),
            ),
            patch.object(self.ctx.updater, "_background_deliver", AsyncMock()),
        ):
            await self.ctx.updater.check_and_prepare(sid, scheduled=True)
            await self.ctx.updater.drain_background()

        # Record a simulated update.succeeded event without label to verify enrichment.
        await self.store.add_event(
            "update.succeeded",
            {"source_id": sid, "package": "org.demo.tv", "version": "2.0", "auto": True},
        )

        resp = await self.client.get("/api/events/history?limit=10", headers=auth)
        self.assertEqual(resp.status_code, 200)
        events = resp.json()["events"]
        by_kind = {evt["kind"]: evt["payload"] for evt in events}
        self.assertEqual(by_kind["job.done"]["name"], "DemoApp_1.0.apk")
        self.assertEqual(by_kind["update.available"]["label"], "演示电视")
        self.assertTrue(by_kind["update.available"]["auto"])
        self.assertEqual(by_kind["update.succeeded"]["label"], "演示电视")


if __name__ == "__main__":
    unittest.main()
