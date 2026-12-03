"""Observation domain: state snapshot, screenshot, logcat archive.

Snapshot is one shell round-trip, not one per field. Six separate adb calls
cost ~1.5s; a single batch costs ~0.3s. The markers are echoed verbatim so
parsing stays trivial and a missing section degrades to ``None`` instead of
shifting the whole result.
"""

from __future__ import annotations

import asyncio
import io
import re
import struct
import subprocess
import time
import zipfile
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from ..adblink import AdbClient, Probe
from ..adblink.safe import quote_arg, valid_package
from ..config import Settings
from ..store import Store

SNAPSHOT_SCRIPT = r"""
echo '@@FOCUS'
dumpsys window 2>/dev/null | grep -m1 mCurrentFocus
echo '@@WAKE'
dumpsys power 2>/dev/null | grep -m1 'mWakefulness='
echo '@@AUDIO'
dumpsys audio 2>/dev/null | grep -A10 '^- STREAM_MUSIC'
echo '@@BRIGHT'
settings get system screen_brightness 2>/dev/null
echo '@@DISK'
df /data 2>/dev/null | tail -1
echo '@@THERMAL'
dumpsys thermalservice 2>/dev/null | grep mName=CPU
echo '@@INPUT'
dumpsys tv_input 2>/dev/null | grep 'state: 0' | grep -o 'HW[0-9]*'
echo '@@UPTIME'
cat /proc/uptime 2>/dev/null
echo '@@END'
"""

_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^ ]+ [^ ]+ ([^/\s]+)/([^}\s]+)")
# streamVolume is the device-facing value; `Current:` starts with a device id
# and is not the level users see.
_VOLUME_RE = re.compile(r"streamVolume:(\d+)")
_VOLUME_MAX_RE = re.compile(r"Max:\s*(\d+)")
_TEMP_RE = re.compile(r"mValue=([\d.]+)")
_DISK_RE = re.compile(r"(\d+)%")
_SNAPSHOT_MAX_AGE = 1.0


def _section(text: str, name: str) -> str:
    marker = f"@@{name}"
    start = text.find(marker)
    if start < 0:
        return ""
    start = text.find("\n", start)
    if start < 0:
        return ""
    end = text.find("\n@@", start)
    return text[start + 1 : end if end >= 0 else len(text)].strip()


def _to_jpeg(raw: bytes, width: int) -> tuple[bytes, int, int]:
    """Turn a raw screencap frame into a phone-friendly JPEG.

    The device renders at 1920x1080 and emits RGBA_8888 with a 12- or 16-byte
    header (newer builds append a colorspace field). Encoding to PNG on the
    device costs ~2.8s; shipping raw costs ~0.8s, so the JPEG work belongs here.
    """
    w, h, _fmt = struct.unpack_from("<III", raw, 0)
    offset = len(raw) - w * h * 4
    if offset not in (12, 16):
        raise RuntimeError(f"unexpected screencap header size {offset}")

    image = Image.frombytes("RGBA", (w, h), raw[offset:])
    try:
        if width and image.width > width:
            height = max(1, round(image.height * width / image.width))
            resized = image.resize((width, height), Image.LANCZOS)
            image.close()
            image = resized
        rgb = image.convert("RGB")
        try:
            buffer = io.BytesIO()
            rgb.save(buffer, "JPEG", quality=80, optimize=True)
            return buffer.getvalue(), w, h
        finally:
            rgb.close()
    finally:
        image.close()


class Observer:
    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._snapshot: tuple[int, float, dict[str, Any]] | None = None
        self._snapshot_task: tuple[int, asyncio.Task[dict[str, Any]]] | None = None
        self._shot: tuple[float, bytes] | None = None
        self._shot_lock = asyncio.Lock()
        self.last_frame_size: tuple[int, int] | None = None

    # -- snapshot ----------------------------------------------------------
    async def snapshot(self) -> dict[str, Any]:
        while True:
            self._probe.require_online()
            connection = self._probe.connection_epoch
            if self._snapshot:
                cached_connection, sampled, data = self._snapshot
                if (
                    cached_connection == connection
                    and time.monotonic() - sampled < _SNAPSHOT_MAX_AGE
                ):
                    return data

            pending = self._snapshot_task
            if pending and pending[0] == connection and not pending[1].done():
                task = pending[1]
            else:
                task = asyncio.create_task(self._collect_snapshot(connection))
                task.add_done_callback(self._observe_snapshot_result)
                self._snapshot_task = (connection, task)

            # A cancelled HTTP request must not cancel the shared ADB call.
            data = await asyncio.shield(task)
            if self._probe.connection_epoch == connection:
                self._probe.require_online()
                return data

    @staticmethod
    def _observe_snapshot_result(task: asyncio.Task[dict[str, Any]]) -> None:
        # Retrieve errors even when every HTTP caller has already gone away.
        if not task.cancelled():
            task.exception()

    async def _collect_snapshot(self, connection: int) -> dict[str, Any]:
        raw = await self._adb.shell(SNAPSHOT_SCRIPT, timeout=self._s.long_timeout)

        focus = _section(raw, "FOCUS")
        match = _FOCUS_RE.search(focus)
        package = match.group(1) if match else None
        activity = f"{match.group(1)}/{match.group(2)}" if match else None

        audio = _section(raw, "AUDIO")
        volume_match = _VOLUME_RE.search(audio)
        volume_max_match = _VOLUME_MAX_RE.search(audio)

        bright_raw = _section(raw, "BRIGHT").strip()
        disk_raw = _section(raw, "DISK")
        disk_match = _DISK_RE.search(disk_raw)

        thermal_raw = _section(raw, "THERMAL")
        temp_match = _TEMP_RE.search(thermal_raw)
        uptime_raw = _section(raw, "UPTIME").split()
        inputs = sorted(
            {line.strip() for line in _section(raw, "INPUT").splitlines() if line.strip()}
        )

        data = {
            "online": True,
            "package": package,
            "activity": activity,
            "screen": "on" if "Awake" in _section(raw, "WAKE") else "off",
            "volume": int(volume_match.group(1)) if volume_match else None,
            "volume_max": int(volume_max_match.group(1)) if volume_max_match else None,
            "muted": "Muted: true" in audio,
            "brightness": int(bright_raw) if bright_raw.isdigit() else None,
            "storage_used_pct": int(disk_match.group(1)) if disk_match else None,
            "storage_line": disk_raw or None,
            "cpu_temp_c": float(temp_match.group(1)) if temp_match else None,
            "uptime_s": int(float(uptime_raw[0])) if uptime_raw else None,
            # Connected passthrough inputs (HW2/HW3/...). Not "the input being
            # watched" - when an app is in front, several inputs can still be
            # connected. Treat as inventory, not as current state.
            "tv_inputs": inputs or None,
            "sampled_at": time.time(),
        }
        if self._probe.connection_epoch == connection:
            self._snapshot = (connection, time.monotonic(), data)
        return data

    # -- screenshot --------------------------------------------------------
    async def screenshot(
        self,
        max_age: float = 3.0,
        width: int = 1280,
        raw: bool = False,
        fresh: bool = False,
    ) -> tuple[bytes, str]:
        """Return (payload, mime).

        Default path grabs a raw frame and encodes JPEG here: 1.5 MB PNG is
        ~2.8s of device-side encoding, raw transport is ~0.8s. ``raw=True``
        keeps the untouched PNG for cases where pixels matter.

        ``fresh=True`` bypasses and then clears the frame cache, so a caller
        that only screenshots on demand never gets a picture older than its
        own request.
        """
        if raw:
            async with self._shot_lock:
                self._probe.require_online()
                png = await self._adb.exec_out(
                    "screencap", "-p", timeout=self._s.long_timeout
                )
                if not png.startswith(b"\x89PNG"):
                    raise RuntimeError("screencap did not return a PNG")
                if len(png) >= 24:
                    pw, ph = struct.unpack_from(">II", png, 16)
                    self.last_frame_size = (pw, ph)
                return png, "image/png"

        frame = await self._frame(0.0 if fresh else max_age, drop=fresh)
        jpeg, orig_w, orig_h = await asyncio.to_thread(_to_jpeg, frame, width)
        self.last_frame_size = (orig_w, orig_h)
        return jpeg, "image/jpeg"

    async def _frame(self, max_age: float, drop: bool = False) -> bytes:
        async with self._shot_lock:
            if not drop and self._shot and time.time() - self._shot[0] < max_age:
                return self._shot[1]
            self._probe.require_online()
            raw = await self._adb.exec_out("screencap", timeout=self._s.long_timeout)
            self._shot = None if drop else (time.time(), raw)
            return raw

    # -- apps --------------------------------------------------------------
    async def apps(self) -> list[dict[str, Any]]:
        self._probe.require_online()
        raw = await self._adb.shell(
            "echo '@@ALL'; pm list packages -3; echo '@@DISABLED'; pm list packages -3 -d",
            timeout=self._s.long_timeout,
        )
        all_section = _section(raw, "ALL")
        disabled_section = _section(raw, "DISABLED")
        if all_section or disabled_section:
            packages = sorted(
                line.removeprefix("package:").strip()
                for line in all_section.splitlines()
                if line.startswith("package:")
            )
            disabled = {
                line.removeprefix("package:").strip()
                for line in disabled_section.splitlines()
                if line.startswith("package:")
            }
        else:
            packages = sorted(
                line.removeprefix("package:").strip()
                for line in raw.splitlines()
                if line.startswith("package:")
            )
            disabled = set()
        return [{"package": pkg, "disabled": pkg in disabled} for pkg in packages]


_AAPT_LABEL_RE = re.compile(r"^(application-label(?:-[A-Za-z0-9-]+)?):'(.*)'$")
_AAPT_PACKAGE_RE = re.compile(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'")
_AAPT_ICON_RE = re.compile(r"^application-icon-(\d+):'([^']+)'$")
_AAPT_APP_ICON_RE = re.compile(r"^application:.*icon='([^']+)'")
# Prefer Chinese labels first: this firmware's stock apps ship zh-CN resources
# and the default label is often English-only for apps that avoid it.
_LABEL_PREFERENCE = ("application-label-zh-CN", "application-label-zh", "application-label")
_BITMAP_EXTS = (".png", ".webp", ".jpg", ".jpeg")


def _extract_icon(apk: Path, candidates: list[str], dest: Path) -> bool:
    """Extract the best bitmap app icon from an APK and resize to <= 96x96 PNG."""
    bitmap_paths = [p for p in candidates if p.lower().endswith(_BITMAP_EXTS)]
    if not bitmap_paths:
        return False
    try:
        with zipfile.ZipFile(apk, "r") as archive:
            names = set(archive.namelist())
            chosen = next((p for p in bitmap_paths if p in names), None)
            if not chosen:
                return False
            raw = archive.read(chosen)
        with Image.open(io.BytesIO(raw)) as img:
            rgba = img.convert("RGBA")
            try:
                rgba.thumbnail((96, 96), Image.LANCZOS)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(".png.tmp")
                rgba.save(tmp, "PNG", optimize=True)
                tmp.replace(dest)
                return True
            finally:
                rgba.close()
    except Exception:  # noqa: BLE001 - icon extraction is best-effort
        return False


@dataclass(frozen=True)
class ApkInfo:
    package: str
    version_code: int
    version: str | None
    label: str | None
    icon_candidates: tuple[str, ...] = ()


def read_apk_info(apk: Path, *, icon_out: Path | None = None) -> ApkInfo:
    try:
        proc = subprocess.run(
            ["aapt", "dump", "badging", str(apk)],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"aapt failed: {exc}") from exc

    if proc.returncode:
        raise ValueError("aapt could not read the APK manifest")
    labels: dict[str, str] = {}
    icons_by_density: list[tuple[int, str]] = []
    fallback_icons: list[str] = []
    package_match = None
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        label_match = _AAPT_LABEL_RE.match(stripped)
        if label_match:
            labels[label_match.group(1)] = label_match.group(2)
            continue
        if stripped.startswith("package:"):
            package_match = _AAPT_PACKAGE_RE.match(stripped)
            continue
        icon_match = _AAPT_ICON_RE.match(stripped)
        if icon_match:
            icons_by_density.append((int(icon_match.group(1)), icon_match.group(2)))
            continue
        app_icon = _AAPT_APP_ICON_RE.match(stripped)
        if app_icon:
            fallback_icons.append(app_icon.group(1))

    label = next((labels[key] for key in _LABEL_PREFERENCE if labels.get(key)), None)
    if label is None:
        label = next((value for value in labels.values() if value), None)
    if not package_match:
        raise ValueError("APK manifest is missing a package name or version code")
    package, code, version = package_match.groups()
    # Prefer density close to 160-320dpi for crisp <=96px icons without decoding huge assets.
    icons_by_density.sort(key=lambda item: abs(item[0] - 240))
    candidates = tuple([path for _, path in icons_by_density] + fallback_icons)
    if icon_out is not None:
        _extract_icon(apk, list(candidates), icon_out)
    return ApkInfo(package, int(code), version or None, label, candidates)


class Labels:
    """Resolve package names to human labels by pulling each APK once.

    There is no way to read the label over adb shell alone: ``dumpsys package``
    exposes ``labelRes`` (a resource id) but not the resolved string. Pulling
    the APK is cheap here - 47 MB/s over the LAN - and the result is cached in
    SQLite so this runs once per app version.
    """

    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe, store: Store) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._store = store
        self._running = False

    async def refresh(self, force: bool = False) -> dict[str, Any]:
        if self._running:
            return {"skipped": "a refresh is already running"}
        self._running = True
        try:
            self._probe.require_online()
            packages = [item["package"] for item in await self._list()]
            known = await self._store.app_labels()
            todo = packages if force else [pkg for pkg in packages if pkg not in known]

            resolved = 0
            failed: list[dict[str, str]] = []
            for pkg in todo:
                try:
                    label, version = await self._resolve(pkg)
                    if label:
                        await self._store.upsert_app(pkg, label, version)
                        resolved += 1
                    else:
                        failed.append({"package": pkg, "error": "no label in manifest"})
                except Exception as exc:  # noqa: BLE001 - one bad APK must not stop the sweep
                    failed.append({"package": pkg, "error": str(exc)[:160]})
                await asyncio.sleep(0)
            return {"resolved": resolved, "total": len(packages), "failed": failed}
        finally:
            self._running = False

    async def _list(self) -> list[dict[str, Any]]:
        raw = await self._adb.shell("pm list packages -3", timeout=self._s.long_timeout)
        return [
            {"package": line.removeprefix("package:").strip()}
            for line in raw.splitlines()
            if line.startswith("package:")
        ]

    async def _resolve(self, package: str) -> tuple[str | None, str | None]:
        package = valid_package(package)
        raw = await self._adb.shell(f"pm path {quote_arg(package)}", timeout=20)
        apk = next(
            (
                line.removeprefix("package:").strip()
                for line in raw.splitlines()
                if line.startswith("package:") and line.rstrip().endswith("base.apk")
            ),
            None,
        )
        if not apk:
            raise RuntimeError("pm path returned no base.apk")

        staging = self._s.data_dir / "tmp"
        staging.mkdir(parents=True, exist_ok=True)
        local = staging / f"{package}.apk"
        try:
            await self._adb.run(["pull", apk, str(local)], timeout=self._s.long_timeout)
            icon_dest = self._s.icons_dir / f"{package}.png"
            info = await asyncio.to_thread(read_apk_info, local, icon_out=icon_dest)
            return info.label, info.version
        finally:
            local.unlink(missing_ok=True)


class LogcatPump:
    """Continuously mirror device logcat into rotated files under data/logcat.

    The point is durability: the TV's own buffer is small and dies with the
    process, so anything worth searching later has to land on disk while the
    device is awake.
    """

    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._task: asyncio.Task | None = None
        self._file = None
        self._current_path: Path | None = None
        self._size = 0
        self._unflushed = 0
        self._last_flush = 0.0
        self._search_lock = asyncio.Lock()

    async def start(self) -> None:
        if not self._s.logcat_enabled:
            return
        self._prune()
        self._task = asyncio.create_task(self._loop(), name="logcat")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._close()

    def _logcat_args(self) -> list[str]:
        return [
            "logcat",
            "-v",
            "threadtime",
            "-b",
            self._s.logcat_buffers,
            self._s.logcat_filter,
        ]

    async def _loop(self) -> None:
        queue = self._probe.subscribe()
        online_event = asyncio.Event()

        async def _watch_online() -> None:
            # Drain probe events continuously so job/transfer chatter never fills
            # the queue and drops a device.online transition.
            while True:
                event = await queue.get()
                if event.get("kind") == "device.online":
                    online_event.set()

        watcher = asyncio.create_task(_watch_online(), name="logcat_online_wakeup")
        try:
            while True:
                if not self._probe.state.online:
                    online_event.clear()
                    if not self._probe.state.online:
                        try:
                            await asyncio.wait_for(online_event.wait(), timeout=15.0)
                        except asyncio.TimeoutError:
                            continue
                    if not self._probe.state.online:
                        continue
                try:
                    async for chunk in self._adb.stream(self._logcat_args()):
                        self._append(chunk)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - reconnect on any failure
                    self._close()
                    await asyncio.sleep(5)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            self._probe.unsubscribe(queue)

    def _path(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return self._s.logcat_dir / f"logcat-{stamp}.log"

    def _append(self, chunk: bytes) -> None:
        if self._file is None:
            path = self._path()
            self._file = open(path, "ab")  # noqa: SIM115 - kept open on purpose
            self._current_path = path
            # Reuse within the same second keeps the existing bytes on disk.
            self._size = self._file.tell()
            self._unflushed = 0
            self._last_flush = time.monotonic()
        self._file.write(chunk)
        self._size += len(chunk)
        self._unflushed += len(chunk)
        now = time.monotonic()
        if self._unflushed >= 65536 or now - self._last_flush >= 2.0:
            self._file.flush()
            self._unflushed = 0
            self._last_flush = now
        if self._size > self._s.logcat_rotate_mb * 1024 * 1024:
            self._close()
            self._prune()

    def _close(self) -> None:
        if self._file is not None:
            try:
                self._file.flush()
            except OSError:
                pass
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None
            self._current_path = None
            self._size = 0
            self._unflushed = 0

    def _prune(self) -> None:
        """Trim the archive to the configured total size, oldest first.

        Explicitly skips the currently open write target so a tiny quota or
        clock skew never unlinks the active file.
        """
        files = sorted(
            self._s.logcat_dir.glob("logcat-*.log"), key=lambda p: p.stat().st_mtime
        )
        total = sum(p.stat().st_size for p in files)
        quota = self._s.logcat_total_mb * 1024 * 1024
        for old in files:
            if total <= quota:
                break
            if self._current_path is not None and old == self._current_path:
                continue
            try:
                size = old.stat().st_size
                old.unlink()
                total -= size
            except OSError:
                continue

    async def tail(self, lines: int = 200) -> list[str]:
        """Return the most recent lines straight from the device's buffers.

        The archive on disk is only rotated every 32 MB, so it can lag behind
        whatever just happened; ``logcat -d -t`` reads what the TV still holds.
        """
        count = max(1, min(lines, 2000))
        out = await self._adb.run(
            [
                "logcat",
                "-d",
                "-v",
                "threadtime",
                "-b",
                self._s.logcat_buffers,
                "-t",
                str(count),
                self._s.logcat_filter,
            ],
            timeout=20,
            check=False,
        )
        return out.decode("utf-8", "replace").splitlines()[-count:]

    # -- search ------------------------------------------------------------
    async def search(self, needle: str = "", limit: int = 200, package: str = "") -> list[str]:
        if limit <= 0:
            return []
        async with self._search_lock:
            return await asyncio.to_thread(self._search_files, needle, limit, package)

    def _search_files(self, needle: str, limit: int, package: str) -> list[str]:
        files = sorted(self._s.logcat_dir.glob("logcat-*.log"), reverse=True)
        hits: list[str] = []
        for path in files:
            recent: deque[str] = deque(maxlen=limit - len(hits))
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        if needle and needle not in line:
                            continue
                        if package and package not in line:
                            continue
                        recent.append(line.rstrip("\n"))
            except OSError:
                continue
            hits[:0] = recent
            if len(hits) == limit:
                break
        return hits
