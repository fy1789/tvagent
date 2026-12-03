"""Control domain: key events, tap, volume, text entry, app launch."""

from __future__ import annotations

import base64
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
    "tv_input": 178,
    "settings": 176,
    "rewind": 89,
    "fast_forward": 90,
}

ADB_KEYBOARD_PACKAGE = "com.android.adbkeyboard"

# adb `input text` only carries ASCII reliably; non-ASCII needs ADBKeyboard
# installed on the device, otherwise we refuse early instead of typing garbage.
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
        self._adb_kb_cache: tuple[int, bool] | None = None

    async def has_adb_keyboard(self) -> bool:
        epoch = getattr(self._probe, "connection_epoch", 0)
        if self._adb_kb_cache is not None and self._adb_kb_cache[0] == epoch:
            return self._adb_kb_cache[1]
        raw = await self._adb.shell(
            f"pm list packages {quote_arg(ADB_KEYBOARD_PACKAGE)}", timeout=15
        )
        present = f"package:{ADB_KEYBOARD_PACKAGE}" in {
            line.strip() for line in raw.splitlines()
        }
        self._adb_kb_cache = (epoch, present)
        return present

    async def key(self, name: str) -> dict[str, Any]:
        self._probe.require_online()
        code = KEYCODES.get(name.lower())
        if code is None:
            raise ValueError(f"unknown key '{name}', valid: {', '.join(KEYCODES)}")
        await self._adb.shell(f"input keyevent {code}")
        return {"key": name, "code": code}

    async def tap(self, x: int, y: int) -> dict[str, Any]:
        self._probe.require_online()
        if not (0 <= x <= 7680 and 0 <= y <= 4320):
            raise ValueError("tap coordinates out of valid range (0..7680, 0..4320)")
        await self._adb.shell(f"input tap {int(x)} {int(y)}")
        return {"x": int(x), "y": int(y)}

    async def set_volume(self, level: int, stream: int = 3) -> dict[str, Any]:
        self._probe.require_online()
        if not (0 <= level <= 100):
            raise ValueError("volume level must be between 0 and 100")
        if stream not in (1, 2, 3, 4, 5):
            raise ValueError("unsupported audio stream")
        await self._adb.shell(
            f"cmd media_session volume --stream {int(stream)} --set {int(level)}"
        )
        return {"volume": int(level), "stream": int(stream)}

    async def text(self, value: str) -> dict[str, Any]:
        self._probe.require_online()
        bad = sorted({ch for ch in value if ch not in _TEXT_SAFE})
        if bad:
            if await self.has_adb_keyboard():
                encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
                await self._adb.shell(
                    f"am broadcast -a ADB_INPUT_B64 --es msg {quote_arg(encoded)}",
                    timeout=15,
                )
                return {"length": len(value), "method": "adb_keyboard"}
            raise ValueError(
                "input text only accepts ASCII (install ADBKeyboard for CJK/UTF-8); "
                "unsupported: " + "".join(bad[:8])
            )
        escaped = value.replace(" ", "%s")
        # A double quote in the value used to escape the wrapping quotes and
        # run arbitrary commands; quote_arg closes that hole.
        await self._adb.shell(f"input text {quote_arg(escaped)}")
        return {"length": len(value), "method": "input"}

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
