"""Control domain: key events, text entry, app launch."""

from __future__ import annotations

from typing import Any

from ..adblink import AdbClient, Probe
from ..adblink.safe import quote_arg, valid_package
from ..config import Settings

KEYCODES = {
    "home": 3,
    "back": 4,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "ok": 23,
    "enter": 66,
    "vol_up": 24,
    "vol_down": 25,
    "mute": 164,
    "play_pause": 85,
    "menu": 82,
    "power": 26,
}

# adb `input text` only carries ASCII reliably; non-ASCII needs an IME helper
# app installed on the device, so we refuse early instead of typing garbage.
_TEXT_SAFE = set(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    " .,!?@#$%^&*()-_=+[]{};:'\"/\\|<>~`"
)


class Controller:
    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe

    async def key(self, name: str) -> dict[str, Any]:
        self._probe.require_online()
        code = KEYCODES.get(name.lower())
        if code is None:
            raise ValueError(f"unknown key '{name}', valid: {', '.join(KEYCODES)}")
        await self._adb.shell(f"input keyevent {code}")
        return {"key": name, "code": code}

    async def text(self, value: str) -> dict[str, Any]:
        self._probe.require_online()
        bad = sorted({ch for ch in value if ch not in _TEXT_SAFE})
        if bad:
            raise ValueError(
                "input text only accepts ASCII; unsupported: " + "".join(bad[:8])
            )
        escaped = value.replace(" ", "%s")
        # A double quote in the value used to escape the wrapping quotes and
        # run arbitrary commands; quote_arg closes that hole.
        await self._adb.shell(f"input text {quote_arg(escaped)}")
        return {"length": len(value)}

    async def launch(self, package: str) -> dict[str, Any]:
        self._probe.require_online()
        await self._adb.shell(
            f"monkey -p {quote_arg(valid_package(package))} "
            "-c android.intent.category.LAUNCHER 1",
            timeout=20,
        )
        return {"launched": package}

    async def screen(self, on: bool) -> dict[str, Any]:
        self._probe.require_online()
        # KEYCODE_WAKEUP / KEYCODE_SLEEP; power toggles and would fight the
        # user if the screen is already in the requested state.
        await self._adb.shell(f"input keyevent {224 if on else 223}")
        return {"screen": "on" if on else "off"}
