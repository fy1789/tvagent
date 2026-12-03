"""Connection diagnosis and one-shot repair.

tvagent deliberately does not own the adb connection - that belongs to
``tv_watch.sh`` / ``tv_connect.sh`` on the host. But when the TV drops, the
operator needs to know *which* layer broke and needs one button to try the fix.

So this module only **reads** state locally, and when asked to repair it
delegates to the host's ``tv_connect.sh`` over SSH. Re-implementing the mDNS
discovery inside the container would mean two processes racing to re-bind the
same port - the exact failure mode the current design avoids.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..adblink import AdbClient, Probe
from ..config import Settings
from .deploy import Deployer

SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "BatchMode=yes",
]


class Repairer:
    def __init__(
        self,
        settings: Settings,
        adb: AdbClient,
        probe: Probe,
        deployer: Deployer | None = None,
        notifier: Any = None,
    ) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._deployer = deployer
        self._notifier = notifier
        self._repair_lock = asyncio.Lock()

    async def _tcp_open(self, host: str, port: int) -> bool:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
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

    async def _port_open(self) -> bool:
        return await self._tcp_open(self._s.device_ip, self._s.device_port)

    @staticmethod
    def _parse_host_port(addr: str) -> tuple[str, int] | None:
        raw = addr.strip()
        if not raw or ":" not in raw:
            return None
        host, port_str = raw.rsplit(":", 1)
        host = host.strip().strip("[]")
        if not host or not port_str.isdigit():
            return None
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
        return host, port

    async def diagnose(self) -> dict[str, Any]:
        """Probe each layer independently and explain what broke.

        The three checks are ordered by dependency: a dead adb server makes the
        other two meaningless, and an unreachable port cannot yield a useful
        device state.
        """
        server_ok = await self._adb.server_alive()
        port_ok = await self._port_open()
        adb_state = await self._adb.get_state() if server_ok else "unknown"

        healthy = server_ok and port_ok and adb_state == "device"

        if not server_ok:
            verdict = "宿主 adb server 没在监听，连接维护脚本也无能为力"
            hint = "在宿主机上重启 adb server（tv_watch.sh 会重新接管）"
            can_repair = False
        elif not port_ok:
            verdict = "设备的 5555 端口没有响应：电视关机/断网，或 adb 端口已经漂移"
            hint = "修复会调用宿主机的 tv_connect.sh，先 ping 再走 mDNS 找新端口"
            can_repair = True
        elif adb_state != "device":
            verdict = f"端口通但 adb 状态是 {adb_state}，连接已失效需要重绑"
            hint = "修复会重新 connect 并尝试切回 5555"
            can_repair = True
        else:
            verdict = "连接正常"
            hint = ""
            can_repair = False

        checks: list[dict[str, Any]] = [
            {
                "key": "adb_server",
                "label": "宿主 adb server",
                "ok": server_ok,
                "detail": f"{self._s.adb_server_host}:{self._s.adb_server_port}",
            },
            {
                "key": "device_port",
                "label": "设备端口",
                "ok": port_ok,
                "detail": f"{self._s.device_ip}:{self._s.device_port}",
            },
            {
                "key": "adb_state",
                "label": "adb 连接状态",
                "ok": adb_state == "device",
                "detail": adb_state,
            },
        ]

        arcadia_target = self._parse_host_port(self._s.arcadia_addr)
        if arcadia_target is not None:
            a_host, a_port = arcadia_target
            arcadia_ok = await self._tcp_open(a_host, a_port)
            checks.append(
                {
                    "key": "arcadia",
                    "label": "宿主 Arcadia",
                    "ok": arcadia_ok,
                    "detail": (
                        f"{a_host}:{a_port} 正常"
                        if arcadia_ok
                        else f"{a_host}:{a_port} 无响应（连接守护任务可能已停摆）"
                    ),
                }
            )

        verifier_disabled: list[str] = []
        if healthy and self._deployer is not None:
            try:
                # Diagnose already verified all three transport layers directly; do not
                # race against the 5-second background probe window here.
                verifier_disabled = await self._deployer.disabled_verifiers(require_probe=False)
                checks.append(
                    {
                        "key": "verifier",
                        "label": "系统安装器",
                        "ok": not verifier_disabled,
                        "detail": (
                            f"已禁用: {', '.join(verifier_disabled)}"
                            if verifier_disabled
                            else "已启用"
                        ),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - best-effort check
                checks.append(
                    {
                        "key": "verifier",
                        "label": "系统安装器",
                        "ok": False,
                        "detail": f"检查失败: {str(exc)[:120]}",
                    }
                )

        if verifier_disabled:
            healthy = False
            verdict = f"系统安装器处于禁用状态（{', '.join(verifier_disabled)}），电视端无法自行安装应用"
            hint = "点击「恢复安装器」一键重新启用"

        return {
            "healthy": healthy,
            "verdict": verdict,
            "hint": hint,
            "can_repair": can_repair,
            "verifier_disabled": verifier_disabled,
            "checks": checks,
        }

    async def repair(self) -> dict[str, Any]:
        """Run the host's tv_connect.sh and re-diagnose."""
        if self._repair_lock.locked():
            raise ValueError("已有修复任务正在运行，请稍候")

        async with self._repair_lock:
            if not await self._adb.server_alive():
                raise RuntimeError(
                    "宿主 adb server 不可用，修复脚本同样依赖它；"
                    "请先在宿主机上检查 adb server"
                )

            argv = [
                "ssh",
                "-i",
                self._s.host_ssh_key,
                *SSH_OPTS,
                f"{self._s.host_ssh_user}@{self._s.host_addr}",
                self._s.repair_script,
            ]

            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(
                    proc.communicate(), timeout=self._s.repair_timeout
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                msg = f"修复脚本超过 {self._s.repair_timeout:.0f}s 未返回"
                if self._notifier:
                    await self._notifier.notify("repair.failed", "连接修复超时", msg)
                raise RuntimeError(msg) from None

            script_output = out.decode("utf-8", "replace").strip()
            error_output = err.decode("utf-8", "replace").strip()
            if proc.returncode != 0 and not script_output:
                msg = error_output[:300] or f"ssh exited with {proc.returncode}"
                if self._notifier:
                    await self._notifier.notify("repair.failed", "连接修复失败", msg)
                raise RuntimeError(msg)

            # tv_connect.sh prints exactly one status word on success paths.
            await asyncio.sleep(1)
            await self._probe.refresh_now()
            diagnosis = await self.diagnose()
            if not diagnosis["healthy"] and self._notifier:
                await self._notifier.notify(
                    "repair.failed",
                    "连接修复未生效",
                    f"{script_output or '无输出'} · {diagnosis['verdict']}",
                    data={"script_output": script_output, "verdict": diagnosis["verdict"]},
                )
            return {
                "script_output": script_output,
                "error_output": error_output,
                "fixed": diagnosis["healthy"],
                "diagnosis": diagnosis,
            }
