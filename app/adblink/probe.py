"""Device presence tracking.

Two independent signals, because each alone lies:

* a TCP connect to the device's adb port proves the TV is reachable right now
* ``adb get-state`` proves the adb server has a usable transport

``get-state`` can report ``device`` from a transport that has already gone
stale, and a live TCP port says nothing about whether adbd will answer. Both
must agree before we call the device online.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from ..config import Settings
from .client import AdbClient


@dataclass
class DeviceState:
    online: bool = False
    adb_state: str = "unknown"
    last_change: float = field(default_factory=time.time)
    last_seen: float = 0.0
    reason: str = "starting"
    # Counters since the process started. The TV is asleep most of the day, so
    # "how often did it drop" is more useful than a single timestamp.
    online_seconds: float = 0.0
    online_since: float = 0.0
    offline_count: int = 0
    last_offline_at: float = 0.0

    def as_dict(self) -> dict:
        online_seconds = self.online_seconds
        if self.online and self.online_since:
            online_seconds += max(0.0, time.time() - self.online_since)
        return {
            "online": self.online,
            "adb_state": self.adb_state,
            "last_change": self.last_change,
            "last_seen": self.last_seen,
            "reason": self.reason,
            "online_seconds": round(online_seconds),
            "offline_count": self.offline_count,
            "last_offline_at": self.last_offline_at,
        }


class Probe:
    def __init__(self, settings: Settings, adb: AdbClient) -> None:
        self._s = settings
        self._adb = adb
        self.state = DeviceState()
        self.connection_epoch = 0
        self._subscribers: set[asyncio.Queue] = set()
        self._task: asyncio.Task | None = None

    # -- subscriptions -----------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, payload: dict) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # A slow SSE client must never stall the event publisher.
                pass

    def _publish(self, payload: dict) -> None:
        self.publish(payload)

    async def refresh_now(self) -> DeviceState:
        """Immediately run a probe tick to refresh online state (e.g. after repair)."""
        await self._tick()
        return self.state

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="probe")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _port_open(self) -> bool:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._s.device_ip, self._s.device_port),
                timeout=self._s.probe_tcp_timeout,
            )
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - loop must survive
                self.state.reason = f"probe error: {exc}"
            await asyncio.sleep(self._s.probe_interval)

    async def _tick(self) -> None:
        if not await self._port_open():
            await self._set(False, "unknown", "tcp closed")
            return

        adb_state = await self._adb.get_state()
        online = adb_state == "device"
        await self._set(online, adb_state, "tcp open" if online else f"state={adb_state}")
        if online:
            self.state.last_seen = time.time()

    async def _set(self, online: bool, adb_state: str, reason: str) -> None:
        changed = online != self.state.online
        self.state.adb_state = adb_state
        self.state.reason = reason
        if changed:
            now = time.time()
            if self.state.online and self.state.online_since:
                self.state.online_seconds += max(0.0, now - self.state.online_since)
            if not online:
                self.state.offline_count += 1
                self.state.last_offline_at = now
            self.connection_epoch += 1
            self.state.online = online
            self.state.online_since = now if online else 0.0
            self.state.last_change = now
            self._publish(
                {
                    "kind": "device.online" if online else "device.offline",
                    "ts": self.state.last_change,
                    "state": self.state.as_dict(),
                }
            )

    # -- queries -----------------------------------------------------------
    def require_online(self) -> None:
        from .errors import DeviceOffline

        if not self.state.online:
            raise DeviceOffline(
                f"TV is not reachable ({self.state.reason}); it is probably "
                "off or asleep"
            )
