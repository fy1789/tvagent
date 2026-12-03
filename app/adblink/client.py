"""Guarded wrapper around the adb CLI.

Design constraint: the container shares the host network namespace and reuses
the adb server that ``tv_watch.sh`` keeps alive on 127.0.0.1:5037. This module
must never start, stop or reconfigure that server. A ``kill-server`` or
``tcpip`` issued from here would break the host watchdog and take the fixed
5555 port down with it.

Two guards enforce that:

1. a verb allowlist, checked before a process is spawned
2. a shell-prefix denylist for the cases where the verb is ``shell``

All commands are serialised through a single lock. Concurrent adb invocations
interleave their output, and a ``pm install`` racing an ``input keyevent`` can
leave the device in a half-applied state. Serialising costs a few milliseconds
and removes a whole class of bugs.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import signal
from typing import Sequence

from ..config import Settings
from .errors import AdbError, AdbServerDown, AdbTimeout, CommandForbidden

# Verbs we are willing to run. Anything else is rejected.
ALLOWED_VERBS = frozenset(
    {
        "shell",
        "exec-out",
        "logcat",
        "install",
        "install-multiple",
        "uninstall",
        "push",
        "pull",
        "devices",
        "get-state",
        "get-serialno",
        "version",
    }
)

# Verbs that would damage the host-side connection keeper.
DENIED_VERBS = frozenset(
    {
        "kill-server",
        "start-server",
        "tcpip",
        "usb",
        "connect",
        "disconnect",
        "reconnect",
        "root",
        "unroot",
        "remount",
        "reboot",
        "sideload",
        "pair",
        "forward",
        "reverse",
    }
)

# Pure local adb server read-only verbs that do not touch the device stream
# and therefore should not queue behind slow installs or APK pulls.
LOCAL_READONLY_VERBS = frozenset({"get-state", "devices", "version"})

# Shell commands that must never reach the device.
DENIED_SHELL_PREFIXES = (
    "reboot",
    "stop adbd",
    "start adbd",
    "setprop service.adb",
    "setprop persist.adb",
    "settings put global adb",
    "settings put secure adb",
    "rm -rf /",
)

_SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\r\n`])")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")


def _normalize_shell_segment(segment: str) -> str:
    text = segment.strip()
    if not text:
        return ""
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    if not tokens:
        return ""
    # Strip directory prefix from the executable (e.g. /system/bin/reboot -> reboot).
    tokens[0] = tokens[0].rsplit("/", 1)[-1]
    return " ".join(tokens).lower()


def _iter_shell_segments(command: str) -> list[str]:
    segments: list[str] = []
    # Also inspect command substitutions like $(reboot).
    for match in re.finditer(r"\$\(([^)]*)\)", command):
        segments.extend(_SHELL_SPLIT_RE.split(match.group(1)))
    segments.extend(_SHELL_SPLIT_RE.split(command))
    return segments


class AdbClient:
    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._lock = asyncio.Lock()

    # -- guards ------------------------------------------------------------
    def check(self, args: Sequence[str]) -> None:
        if not args:
            raise CommandForbidden("empty adb command")
        verb = args[0]
        if verb in DENIED_VERBS:
            raise CommandForbidden(f"verb refused by design: {verb}")
        if verb not in ALLOWED_VERBS:
            raise CommandForbidden(f"verb not in allowlist: {verb}")

        if verb in ("shell", "exec-out") and len(args) > 1:
            joined = " ".join(args[1:]).strip()
            for raw_seg in _iter_shell_segments(joined):
                norm = _normalize_shell_segment(raw_seg)
                if not norm:
                    continue
                for prefix in DENIED_SHELL_PREFIXES:
                    if norm == prefix or norm.startswith(prefix + " ") or (
                        prefix.endswith("/") and norm.startswith(prefix)
                    ) or norm.startswith(prefix + "."):
                        raise CommandForbidden(f"shell command refused: {prefix}")
                    # Also match `settings put global adb_enabled ...` / `setprop service.adb...`
                    if prefix in (
                        "setprop service.adb",
                        "setprop persist.adb",
                        "settings put global adb",
                        "settings put secure adb",
                    ) and norm.startswith(prefix):
                        raise CommandForbidden(f"shell command refused: {prefix}")

    async def server_alive(self) -> bool:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._s.adb_server_host, self._s.adb_server_port),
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

    # -- execution ---------------------------------------------------------
    def _argv(self, args: Sequence[str], serial: bool) -> list[str]:
        argv = [self._s.adb_bin]
        if serial:
            argv += ["-s", self._s.serial]
        argv += list(args)
        return argv

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["ADB_SERVER_SOCKET"] = (
            f"tcp:{self._s.adb_server_host}:{self._s.adb_server_port}"
        )
        # The client must not try to discover devices over mDNS on its own;
        # that is the host watchdog's job.
        env["ADB_MDNS"] = "0"
        return env

    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        serial: bool = True,
        check: bool = True,
    ) -> bytes:
        self.check(args)
        if not await self.server_alive():
            raise AdbServerDown(
                f"adb server {self._s.adb_server_host}:{self._s.adb_server_port} "
                "is not answering; the host watchdog owns it"
            )

        limit = timeout if timeout is not None else self._s.cmd_timeout
        argv = self._argv(args, serial)

        async def _exec() -> tuple[asyncio.subprocess.Process, bytes, bytes]:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env(),
                start_new_session=True,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=limit)
            except asyncio.TimeoutError:
                self._reap(proc)
                raise AdbTimeout(f"adb {' '.join(args)[:80]} exceeded {limit}s")
            return proc, out, err

        if args[0] in LOCAL_READONLY_VERBS:
            proc, out, err = await _exec()
        else:
            async with self._lock:
                proc, out, err = await _exec()

        if check and proc.returncode != 0:
            detail = (err or out).decode("utf-8", "replace").strip()
            raise AdbError(detail or f"adb exited with {proc.returncode}")
        return out

    @staticmethod
    def _reap(proc: asyncio.subprocess.Process) -> None:
        # start_new_session gives the child its own process group, so killing
        # the group also takes down any helper it spawned (e.g. install server).
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def shell(self, command: str, *, timeout: float | None = None) -> str:
        out = await self.run(["shell", command], timeout=timeout)
        return out.decode("utf-8", "replace").strip()

    async def exec_out(self, *args: str, timeout: float | None = None) -> bytes:
        return await self.run(["exec-out", *args], timeout=timeout)

    async def get_state(self) -> str:
        """Return adb's view of the device: device / offline / unknown."""
        try:
            out = await self.run(["get-state"], timeout=5.0, check=False)
        except AdbError:
            return "unknown"
        return out.decode("utf-8", "replace").strip() or "unknown"

    # -- streaming ---------------------------------------------------------
    async def stream(self, args: Sequence[str], *, timeout: float | None = None):
        """Yield stdout chunks from a long-running adb command.

        Used by the logcat pump. The caller owns consumption; closing the
        generator kills the process group.
        """
        self.check(args)
        if not await self.server_alive():
            raise AdbServerDown("adb server is not answering")

        argv = self._argv(args, serial=True)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=self._env(),
            start_new_session=True,
        )
        try:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            self._reap(proc)
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001 - best effort on teardown
                pass
