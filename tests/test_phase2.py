"""Regression tests for Phase 2 concurrency, async updates, and security hardening."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from app.adblink.client import AdbClient, LOCAL_READONLY_VERBS
from app.adblink.errors import CommandForbidden
from app.adblink.safe import validate_source_url
from app.config import Settings
from app.domains.deploy import Deployer
from app.domains.observe import LogcatPump, SNAPSHOT_SCRIPT
from app.domains.repair import Repairer
from app.domains.updates import Updater
from app.store import Store


class _MockProbe:
    def __init__(self, online: bool = True) -> None:
        self.state = type("State", (), {"online": online, "reason": "tcp open" if online else "tcp closed"})()
        self.events: list[dict] = []
        self.refreshed = 0

    def require_online(self) -> None:
        if not self.state.online:
            raise RuntimeError("offline")

    def publish(self, payload: dict) -> None:
        self.events.append(payload)

    async def refresh_now(self):
        self.refreshed += 1
        return self.state


class _MockAdb:
    async def server_alive(self) -> bool:
        return True

    async def get_state(self) -> str:
        return "device"

    async def shell(self, cmd: str, *, timeout: float | None = None) -> str:
        return ""

    async def run(self, args, *, timeout: float | None = None, serial: bool = True, check: bool = True) -> bytes:
        return b"Success\n"


class Phase2Tests(unittest.IsolatedAsyncioTestCase):
    def test_shell_check_blocks_bypass_attempts_and_allows_snapshot(self) -> None:
        client = AdbClient(Settings())
        # Legitimate batched scripts must continue to pass.
        client.check(["shell", SNAPSHOT_SCRIPT])
        client.check(["shell", "echo '@@ALL'; pm list packages -3; echo '@@DISABLED'; pm list packages -3 -d"])
        client.check(["shell", "dumpsys package com.example.app | grep -m1 versionName="])

        # Bypass vectors across separators, paths, env assignments, and subshells.
        for bad in (
            ["shell", "echo hi; reboot"],
            ["shell", "true && /system/bin/reboot"],
            ["shell", "false || FOO=1 /sbin/reboot"],
            ["shell", "echo ok\nstop adbd"],
            ["shell", "echo $(setprop service.adb.tcp.port 5555)"],
            ["shell", "echo $(echo $(reboot))"],
            ["shell", "echo a && (reboot)"],
            ["shell", "pm list packages | settings put global adb_enabled 0"],
            ["exec-out", "echo x; rm -rf /"],
        ):
            with self.assertRaises(CommandForbidden, msg=f"should block {bad}"):
                client.check(bad)

    def test_ssrf_validation(self) -> None:
        self.assertEqual(
            validate_source_url("https://example.com/manifest.json"),
            "https://example.com/manifest.json",
        )
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a.apk",
            "http://127.0.0.1:8666/api/health",
            "http://localhost/test.json",
            "http://[::1]/test.json",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.31.19/manifest.json",
        ):
            with self.assertRaises(ValueError, msg=f"should block {bad}"):
                validate_source_url(bad, allow_private=False)

        # Private LAN is allowed when explicitly enabled, loopback/link-local remain blocked.
        self.assertEqual(
            validate_source_url("http://192.168.31.19/manifest.json", allow_private=True),
            "http://192.168.31.19/manifest.json",
        )
        with self.assertRaises(ValueError):
            validate_source_url("http://127.0.0.1/a.json", allow_private=True)
        with self.assertRaises(ValueError):
            validate_source_url("http://169.254.1.1/a.json", allow_private=True)

        # Literal 198.18.x.x is still rejected, while DNS-resolved Fake-IP (OpenClash/Mihomo) is allowed.
        with self.assertRaises(ValueError):
            validate_source_url("https://198.18.0.159/releases.json", allow_private=False)
        with patch(
            "app.adblink.safe.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("198.18.0.159", 443))],
        ):
            self.assertEqual(
                validate_source_url("https://aliiptv.com/releases.json", allow_private=False, resolve_dns=True),
                "https://aliiptv.com/releases.json",
            )
        with patch(
            "app.adblink.safe.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("192.168.31.19", 443))],
        ):
            with self.assertRaises(ValueError):
                validate_source_url("https://lan.example/releases.json", allow_private=False, resolve_dns=True)

    async def test_local_readonly_verbs_do_not_block_on_device_lock(self) -> None:
        self.assertIn("get-state", LOCAL_READONLY_VERBS)
        client = AdbClient(Settings())

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return b"device\n", b""

        with (
            patch.object(client, "server_alive", AsyncMock(return_value=True)),
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_FakeProc())),
        ):
            await client._lock.acquire()
            try:
                state = await asyncio.wait_for(client.get_state(), timeout=1.0)
                self.assertEqual(state, "device")
            finally:
                client._lock.release()

    async def test_store_prune_history_keeps_active_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                pending_id = await store.enqueue("install", {"path": "/a.apk"})
                done_id = await store.enqueue("install", {"path": "/b.apk"})
                await store.finish(done_id, "done")
                old_ts = time.time() - 40 * 86400
                await store._write("UPDATE jobs SET updated_at=? WHERE id=?", (old_ts, done_id))
                await store._write("UPDATE jobs SET updated_at=? WHERE id=?", (old_ts, pending_id))
                await store.add_event("test.old", {})
                await store._write("UPDATE events SET ts=?", (old_ts,))
                await store.add_event("test.new", {})

                res = await store.prune_history(events_keep_days=14, jobs_keep_days=30)
                self.assertEqual(res["events_deleted"], 1)
                self.assertEqual(res["jobs_deleted"], 1)
                remaining_jobs = await store.list_jobs()
                self.assertEqual([j["id"] for j in remaining_jobs], [pending_id])
            finally:
                await store.close()

    async def test_logcat_prune_skips_active_file_and_tracks_existing_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp), logcat_rotate_mb=1, logcat_total_mb=0)
            settings.ensure_dirs()
            pump = LogcatPump(settings, _MockAdb(), _MockProbe(True))
            fixed_path = settings.logcat_dir / "logcat-20260101-000000.log"
            fixed_path.write_bytes(b"12345")
            with patch.object(pump, "_path", return_value=fixed_path):
                pump._append(b"67890")
                self.assertEqual(pump._size, 10)
                pump._prune()
                self.assertTrue(fixed_path.exists())
            pump._close()

    async def test_updater_install_returns_immediately_and_emits_transfer_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                probe = _MockProbe(online=False)
                adb = _MockAdb()
                updater = Updater(settings, adb, probe, store, Deployer(settings, adb, probe))
                sid = await store.add_source("com.example.tv", "url", "https://example.com/a.apk")
                await store.record_check(sid, "1.2.0", "https://example.com/a.apk", "a.apk", None)

                async def fake_download(source):
                    updater._cache(source["id"]).parent.mkdir(parents=True, exist_ok=True)
                    updater._cache(source["id"]).write_bytes(b"PK\x03\x04dummy")

                with (
                    patch.object(updater, "check", AsyncMock(return_value={
                        "id": sid, "package": "com.example.tv", "kind": "url",
                        "installed": "1.0.0", "latest": "1.2.0", "asset": "a.apk",
                        "update_available": True, "unknown": True, "error": None,
                    })),
                    patch.object(updater, "_download", AsyncMock(side_effect=fake_download)),
                ):
                    resp = await updater.install(sid)
                    self.assertTrue(resp["queued"])
                    self.assertEqual(resp["delivery"]["state"], "downloading")
                    await updater.drain_background()

                transfers = await store.transfers()
                self.assertEqual(transfers[sid]["state"], "ready")
                self.assertTrue(any(e["kind"] == "transfer.updated" for e in probe.events))
                await updater.stop()
            finally:
                await store.close()

    async def test_repair_rejects_concurrent_and_refreshes_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp), arcadia_addr="")
            probe = _MockProbe(True)
            adb = _MockAdb()
            repairer = Repairer(settings, adb, probe)

            started = asyncio.Event()
            release = asyncio.Event()

            class _SlowProc:
                returncode = 0

                async def communicate(self):
                    started.set()
                    await release.wait()
                    return b"ok 192.168.31.79:5555\n", b""

            with (
                patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_SlowProc())),
                patch("asyncio.sleep", AsyncMock()),
                patch.object(repairer, "_port_open", AsyncMock(return_value=True)),
            ):
                t1 = asyncio.create_task(repairer.repair())
                await started.wait()
                with self.assertRaises(ValueError):
                    await repairer.repair()
                release.set()
                res = await t1
                self.assertTrue(res["fixed"])
                self.assertEqual(probe.refreshed, 1)

    async def test_redirect_ssrf_blocked_in_json_url_and_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp), allow_private_sources=False)
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                seen: list[str] = []

                def handler(request: httpx.Request) -> httpx.Response:
                    seen.append(str(request.url))
                    if request.url.host == "public.example":
                        target = (
                            "http://169.254.169.254/latest/meta-data"
                            if "meta" in request.url.path
                            else "http://127.0.0.1:5679/api/cron"
                        )
                        return httpx.Response(302, headers={"Location": target})
                    return httpx.Response(200, json={"leaked": True})

                probe = _MockProbe(True)
                adb = _MockAdb()
                updater = Updater(settings, adb, probe, store, Deployer(settings, adb, probe))
                updater._http = httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), follow_redirects=False
                )

                with self.assertRaises(ValueError):
                    await updater._check_json({"spec": "http://public.example/manifest.json"})
                with self.assertRaises(ValueError):
                    await updater._check_url({"spec": "http://public.example/meta.apk", "version_regex": ""})
                with self.assertRaises(ValueError):
                    await updater._download(
                        {
                            "id": 9,
                            "package": "com.example.tv",
                            "kind": "url",
                            "latest_url": "http://public.example/app.apk",
                            "latest_version": "1.0",
                        }
                    )

                # None of the blocked redirect targets must ever receive a request.
                self.assertTrue(all("127.0.0.1" not in u and "169.254." not in u for u in seen))
                await updater.stop()
            finally:
                await store.close()

    async def test_background_deliver_skips_already_done_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                probe = _MockProbe(True)
                adb = _MockAdb()
                updater = Updater(settings, adb, probe, store, Deployer(settings, adb, probe))
                sid = await store.add_source("com.example.tv", "url", "https://example.com/a.apk")
                await store.record_check(sid, "1.2.0", "https://example.com/a.apk", "a.apk", None)
                await store.start_transfer(sid, "1.2.0", "https://example.com/a.apk", requested=True)
                await store.complete_transfer(sid, "1.2.0")

                dl_mock = AsyncMock()
                apply_mock = AsyncMock()
                with (
                    patch.object(updater, "_download", dl_mock),
                    patch.object(updater, "_apply", apply_mock),
                ):
                    await updater._background_deliver(sid, install_if_online=True)

                dl_mock.assert_not_awaited()
                apply_mock.assert_not_awaited()
                await updater.stop()
            finally:
                await store.close()

    async def test_logcat_loop_drains_probe_events_without_dropping_online(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            from app.adblink.probe import Probe

            adb = _MockAdb()
            probe = Probe(settings, adb)
            probe.state.online = True

            first_stream_started = asyncio.Event()
            release_first_stream = asyncio.Event()
            second_stream_started = asyncio.Event()
            stream_count = 0

            async def fake_stream(_args):
                nonlocal stream_count
                stream_count += 1
                if stream_count == 1:
                    first_stream_started.set()
                    await release_first_stream.wait()
                    return
                second_stream_started.set()
                yield b"boot log line\n"
                await asyncio.sleep(60)

            adb.stream = fake_stream
            pump = LogcatPump(settings, adb, probe)
            task = asyncio.create_task(pump._loop())
            try:
                await asyncio.wait_for(first_stream_started.wait(), timeout=2.0)
                # Flood > 40 unrelated events while logcat is streaming (queue maxsize=32).
                for i in range(45):
                    probe.publish({"kind": "job.updated", "job_id": i})
                await asyncio.sleep(0.05)

                # Simulate offline -> stream EOF -> immediate online transition.
                probe.state.online = False
                release_first_stream.set()
                await asyncio.sleep(0.05)
                probe.state.online = True
                probe.publish({"kind": "device.online"})
                # Must wake immediately via online_event rather than waiting 15s fallback.
                await asyncio.wait_for(second_stream_started.wait(), timeout=1.5)
                self.assertEqual(stream_count, 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                pump._close()

    async def test_resume_transfers_rechecks_state_after_acquiring_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp))
            settings.ensure_dirs()
            store = Store(Path(tmp) / "state.db")
            await store.open()
            try:
                probe = _MockProbe(True)
                adb = _MockAdb()
                updater = Updater(settings, adb, probe, store, Deployer(settings, adb, probe))
                sid = await store.add_source("com.example.tv", "url", "https://example.com/a.apk", auto_install=True)
                await store.record_check(sid, "1.2.0", "https://example.com/a.apk", "a.apk", None)
                await store.start_transfer(sid, "1.2.0", "https://example.com/a.apk", requested=True)

                # Simulate first transfers() snapshot seeing 'downloading', while by the time lock is acquired it is 'done'.
                stale_snapshot = await store.transfers()
                await store.complete_transfer(sid, "1.2.0")
                fresh_snapshot = await store.transfers()

                dl_mock = AsyncMock()
                apply_mock = AsyncMock()
                with (
                    patch.object(store, "transfers", AsyncMock(side_effect=[stale_snapshot, fresh_snapshot])),
                    patch.object(updater, "_download", dl_mock),
                    patch.object(updater, "_apply", apply_mock),
                ):
                    await updater.resume_transfers()

                dl_mock.assert_not_awaited()
                apply_mock.assert_not_awaited()
                await updater.stop()
            finally:
                await store.close()


if __name__ == "__main__":
    unittest.main()
