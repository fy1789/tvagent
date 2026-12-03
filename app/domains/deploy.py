"""Deploy domain: APK install with TCL verifier bypass, permission presets.

TCL ships a modified PackageInstaller that only accepts launchers whose package
is whitelisted or whose signature matches the stock launcher. Anything else
fails with INSTALL_FAILED_VERIFICATION_FAILURE.

The working trick is to leave PMS with no verifier bound: disable the installer
package, install, re-enable. The window is short and the re-enable lives in a
``finally`` block, because leaving the installer disabled breaks on-device
installs until someone fixes it by hand.
"""

from __future__ import annotations

import logging
import re
from shlex import quote
from pathlib import Path
from typing import Any

from ..adblink import AdbClient, AdbError, Probe
from ..adblink.safe import quote_arg, valid_component, valid_package
from ..config import Settings

log = logging.getLogger("tvagent.deploy")

VERIFIER_PACKAGES = ("com.android.packageinstaller", "com.google.android.packageinstaller")

PRESETS: dict[str, list[str]] = {
    # Aerial launcher: WRITE_SECURE_SETTINGS for screensaver_components,
    # appops for the guard service and self-update path.
    "aerial": [
        "pm grant app.orchard.tv android.permission.WRITE_SECURE_SETTINGS",
        "pm grant app.orchard.tv android.permission.ACCESS_FINE_LOCATION",
        "appops set app.orchard.tv SYSTEM_ALERT_WINDOW allow",
        "appops set app.orchard.tv WRITE_SETTINGS allow",
        "appops set app.orchard.tv REQUEST_INSTALL_PACKAGES allow",
        "appops set app.orchard.tv GET_USAGE_STATS allow",
        "appops set app.orchard.tv ACCESS_RESTRICTED_SETTINGS allow",
        "appops set app.orchard.tv AUTO_START allow",
        "appops set app.orchard.tv ASSOC_START allow",
        "cmd notification allow_listener app.orchard.tv/app.orchard.tv.guard.RevivalListener",
    ],
    # tvhome-zh / Tarang / Tigris only need usage stats for their own widgets.
    "launcher": [
        "appops set {pkg} GET_USAGE_STATS allow",
        "appops set {pkg} SYSTEM_ALERT_WINDOW allow",
    ],
}

_FAILURE_RE = re.compile(r"Failure \[([A-Z0-9_]+)\]")

INSTALL_ERROR_HINTS: dict[str, str] = {
    "INSTALL_FAILED_VERIFICATION_FAILURE": "TCL 安装器签名校验拦截：请检查系统安装器停用步骤或重新重试",
    "INSTALL_FAILED_VERSION_DOWNGRADE": "版本号降级被拒：电视已安装更高版本，需先卸载旧版或换用更新包",
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "签名不一致：新 APK 签名与电视已有同名应用冲突，需先卸载原应用再安装",
    "INSTALL_FAILED_NO_MATCHING_ABIS": "CPU 架构不兼容：APK 不包含电视支持的 ABI（请确认选择 arm64-v8a / armeabi-v7a / universal 包）",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "电视存储空间不足：请清理无用应用或缓存后重试",
    "INSTALL_FAILED_OLDER_SDK": "系统版本过低：该 APK 要求更高的 Android 版本",
    "INSTALL_FAILED_NEWER_SDK": "目标 SDK 过高/不兼容当前固件",
    "INSTALL_PARSE_FAILED_NOT_APK": "文件不是合法的 APK 包，可能下载不完整或拿到错误页",
    "INSTALL_PARSE_FAILED_NO_CERTIFICATES": "APK 未签名或签名损坏，请检查来源包",
    "INSTALL_FAILED_INVALID_APK": "APK 文件损坏或清单无效，请重新下载后重试",
    "INSTALL_FAILED_TEST_ONLY": "该 APK 标记为 testOnly 测试包，非调试模式无法直接安装",
    "INSTALL_FAILED_ALREADY_EXISTS": "同名应用已存在且未能覆盖，请检查是否需要卸载后重装",
    "INSTALL_FAILED_USER_RESTRICTED": "当前用户被限制安装应用，请检查电视端未知来源/安全设置",
}


def explain_install_error(text: str) -> str:
    """Format an adb install failure with a concise Chinese explanation when known."""
    match = _FAILURE_RE.search(text)
    if match:
        code = match.group(1)
        hint = INSTALL_ERROR_HINTS.get(code)
        if hint:
            return f"{code}（{hint}）"
        return code
    for code, hint in INSTALL_ERROR_HINTS.items():
        if code in text:
            return f"{code}（{hint}）"
    return text[:200]


class Deployer:
    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._installing = False

    @property
    def installing(self) -> bool:
        return self._installing

    async def install_standard(self, apk: Path) -> dict[str, Any]:
        self._probe.require_online()
        out = await self._adb.run(["install", "-r", str(apk)], timeout=self._s.long_timeout)
        text = out.decode("utf-8", "replace").strip()
        if "Success" not in text.splitlines():
            raise AdbError(text[-400:] or "Package Manager did not confirm installation")
        return {"ok": True, "steps": [{"step": "install", "ok": True, "output": text[-400:]}]}

    async def installed_code(self, package: str) -> int | None:
        self._probe.require_online()
        raw = await self._adb.shell(f"pm list packages --show-versioncode {quote(package)}")
        for line in raw.splitlines():
            found, sep, version = line.partition(" versionCode:")
            # Multi-user output can add lines we do not care about; skip them
            # instead of failing the whole lookup.
            if not sep or not found.startswith("package:"):
                continue
            version = version.strip()
            if not version.isdecimal():
                continue
            if found == f"package:{package}":
                return int(version)
        return None

    # -- verifier bypass ---------------------------------------------------
    async def _installed(self) -> str | None:
        raw = await self._adb.shell("pm list packages", timeout=20)
        present = {
            line.removeprefix("package:").strip()
            for line in raw.splitlines()
            if line.startswith("package:")
        }
        for pkg in VERIFIER_PACKAGES:
            if pkg in present:
                return pkg
        return None

    async def _is_disabled(self, pkg: str) -> bool:
        raw = await self._adb.shell("pm list packages -d", timeout=20)
        disabled = {
            line.removeprefix("package:").strip()
            for line in raw.splitlines()
            if line.startswith("package:")
        }
        return pkg in disabled

    async def disabled_verifiers(self, *, require_probe: bool = True) -> list[str]:
        """Return installed VERIFIER_PACKAGES currently disabled on the TV."""
        if self._installing:
            return []
        if require_probe:
            self._probe.require_online()
        raw = await self._adb.shell("pm list packages -d", timeout=20)
        disabled = {
            line.removeprefix("package:").strip()
            for line in raw.splitlines()
            if line.startswith("package:")
        }
        return [pkg for pkg in VERIFIER_PACKAGES if pkg in disabled]

    async def restore_verifiers(self) -> dict[str, Any]:
        """Re-enable any VERIFIER_PACKAGES left disabled on the TV."""
        self._probe.require_online()
        targets = await self.disabled_verifiers()
        results: list[dict[str, Any]] = []
        for pkg in targets:
            out = await self._adb.run(
                ["shell", f"pm enable {quote_arg(pkg)}"], timeout=20, check=False
            )
            text = out.decode("utf-8", "replace").strip()
            ok = "Error" not in text and "Exception" not in text
            results.append({"package": pkg, "ok": ok, "output": text[:200]})
        remaining = await self.disabled_verifiers()
        return {
            "ok": not remaining and all(item["ok"] for item in results),
            "restored": [item["package"] for item in results if item["ok"]],
            "remaining_disabled": remaining,
            "results": results,
        }

    async def install(self, apk: Path) -> dict[str, Any]:
        """Install an APK, temporarily unbinding the TCL verifier.

        This is the only install path for uploads, queued jobs and update
        subscriptions alike: a bare ``adb install`` is rejected by TCL's
        PackageInstaller with INSTALL_FAILED_VERIFICATION_FAILURE.
        """
        self._probe.require_online()
        steps: list[dict[str, Any]] = []
        warning: str | None = None

        verifier = await self._installed()
        was_disabled = False
        if verifier:
            was_disabled = await self._is_disabled(verifier)
            steps.append({"step": "probe", "verifier": verifier, "already_disabled": was_disabled})

        self._installing = True
        try:
            if verifier and not was_disabled:
                await self._adb.shell(f"pm disable-user {quote_arg(verifier)}", timeout=20)
                steps.append({"step": "disable", "target": verifier, "ok": True})

            out = await self._adb.run(
                ["install", "-r", "-g", str(apk)],
                timeout=self._s.long_timeout,
                check=False,
            )
            text = out.decode("utf-8", "replace").strip()
            ok = "Success" in text
            steps.append({"step": "install", "ok": ok, "output": text[-400:]})
            if not ok:
                raise RuntimeError(f"install rejected: {explain_install_error(text)}")
        finally:
            try:
                if verifier and not was_disabled:
                    warning = await self._restore(verifier, steps)
            finally:
                self._installing = False

        result: dict[str, Any] = {"ok": True, "steps": steps, "degraded": warning is not None}
        if warning:
            result["warning"] = warning
        return result

    async def _restore(self, verifier: str, steps: list[dict[str, Any]]) -> str | None:
        """Re-enable the stock installer, returning a warning instead of raising.

        A failure here leaves the TV unable to install anything from its own
        UI, so it has to surface in the caller's result, not only in the logs.
        """
        try:
            await self._adb.shell(f"pm enable {quote_arg(verifier)}", timeout=20)
            steps.append({"step": "enable", "target": verifier, "ok": True})
            return None
        except Exception as exc:  # noqa: BLE001 - surfaced as a warning
            warning = f"installer left disabled, run: adb shell pm enable {verifier}"
            steps.append(
                {
                    "step": "enable",
                    "target": verifier,
                    "ok": False,
                    "error": str(exc),
                    "warning": warning,
                }
            )
            log.error("%s (%s)", warning, exc)
            return warning

    # -- presets -----------------------------------------------------------
    async def apply_preset(self, name: str, package: str = "") -> dict[str, Any]:
        self._probe.require_online()
        commands = PRESETS.get(name)
        if not commands:
            raise ValueError(f"unknown preset '{name}', valid: {', '.join(PRESETS)}")
        results = []
        for template in commands:
            if "{pkg}" in template:
                if not package:
                    raise ValueError("this preset needs a package name")
                command = template.replace("{pkg}", quote_arg(valid_package(package)))
            else:
                command = template

            out = await self._adb.run(["shell", command], timeout=20, check=False)
            text = out.decode("utf-8", "replace").strip()
            # Unknown appops names are expected on this firmware and harmless.
            ok = "Unknown operation" not in text and "Error" not in text
            results.append({"cmd": command, "ok": ok, "output": text[:200]})
        return {"preset": name, "results": results}

    # -- home activity -----------------------------------------------------
    async def set_home(self, component: str) -> dict[str, Any]:
        self._probe.require_online()
        component = valid_component(component)
        out = await self._adb.run(
            ["shell", f"cmd package set-home-activity {quote_arg(component)}"],
            timeout=20,
            check=False,
        )
        text = out.decode("utf-8", "replace").strip()
        ok = "Error" not in text and "Exception" not in text
        return {"component": component, "ok": ok, "output": text[:300]}
