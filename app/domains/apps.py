"""App management on the TV: uninstall, disable/enable, clear data.

Every command is restricted to third-party packages (``pm list packages -3``).
Disabling a system package from here could take the launcher or the settings
UI down, and that is not recoverable without adb.
"""

from __future__ import annotations

from typing import Any

from ..adblink import AdbClient, Probe
from ..adblink.safe import quote_arg, valid_package
from ..config import Settings
from ..store import Store


class AppManager:
    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe, store: Store) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._store = store

    async def _require_third_party(self, package: str) -> str:
        package = valid_package(package)
        self._probe.require_online()
        raw = await self._adb.shell("pm list packages -3", timeout=20)
        if f"package:{package}" not in {line.strip() for line in raw.splitlines()}:
            raise ValueError(f"{package} is not an installed third-party app")
        return package

    async def uninstall(self, package: str) -> dict[str, Any]:
        package = await self._require_third_party(package)
        out = await self._adb.run(
            ["shell", f"pm uninstall {quote_arg(package)}"], timeout=60, check=False
        )
        text = out.decode("utf-8", "replace").strip()
        ok = "Success" in text
        if ok:
            await self._store.forget_app(package)
            (self._s.icons_dir / f"{package}.png").unlink(missing_ok=True)
        return {"package": package, "ok": ok, "output": text[:300]}

    async def set_enabled(self, package: str, enabled: bool) -> dict[str, Any]:
        package = await self._require_third_party(package)
        command = "pm enable" if enabled else "pm disable-user --user 0"
        out = await self._adb.run(
            ["shell", f"{command} {quote_arg(package)}"], timeout=20, check=False
        )
        text = out.decode("utf-8", "replace").strip()
        ok = "Error" not in text and "Exception" not in text
        return {
            "package": package,
            "enabled": enabled,
            "ok": ok,
            "output": text[:300],
        }

    async def clear_data(self, package: str) -> dict[str, Any]:
        package = await self._require_third_party(package)
        out = await self._adb.run(
            ["shell", f"pm clear {quote_arg(package)}"], timeout=30, check=False
        )
        text = out.decode("utf-8", "replace").strip()
        ok = "Success" in text
        return {"package": package, "ok": ok, "output": text[:300]}

    async def force_stop(self, package: str) -> dict[str, Any]:
        package = await self._require_third_party(package)
        out = await self._adb.run(
            ["shell", f"am force-stop {quote_arg(package)}"], timeout=20, check=False
        )
        text = out.decode("utf-8", "replace").strip()
        ok = "Error" not in text and "Exception" not in text
        return {"package": package, "ok": ok, "output": text[:300]}
