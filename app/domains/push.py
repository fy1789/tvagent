"""Push domain: get content onto the screen.

Only video has a real receiver on this firmware
(``com.tcl.ui_mediaCenter/VideoPlayerActivity``). Images and web pages resolve
to framework stubs, so they need a display-end APK that the deploy domain can
install. Until that exists we fail loudly instead of launching a black screen.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..adblink import AdbClient, Probe
from ..adblink.safe import quote_arg
from ..config import Settings

REMOTE_DIR = "/sdcard/Download/tvagent"
SUPPORTED = ("video", "image", "url")


class Pusher:
    def __init__(self, settings: Settings, adb: AdbClient, probe: Probe) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe

    async def push(self, kind: str, src: str) -> dict[str, Any]:
        self._probe.require_online()
        if kind not in SUPPORTED:
            raise ValueError(f"kind must be one of {SUPPORTED}")

        if kind == "video":
            return await self._video(src)
        if kind == "image":
            raise NotImplementedError(
                "no image viewer on this firmware (only MediaStub). "
                "Install the display-end APK first."
            )
        raise NotImplementedError(
            "no browser on this firmware (only BrowserStub). "
            "Install the display-end APK first."
        )

    async def _video(self, src: str) -> dict[str, Any]:
        target = src
        local = Path(src)
        if not src.startswith(("http://", "https://")) and local.is_file():
            await self._adb.shell(f"mkdir -p {REMOTE_DIR}", timeout=20)
            remote = f"{REMOTE_DIR}/{local.name}"
            await self._adb.run(["push", str(local), remote], timeout=self._s.long_timeout)
            target = f"file://{remote}"

        if urlparse(target).scheme not in ("http", "https", "file"):
            raise ValueError("src must be an http(s) URL or an existing local file")

        await self._adb.shell(
            "am start -a android.intent.action.VIEW "
            f"-d {quote_arg(target)} -t video/* --activity-clear-top",
            timeout=30,
        )
        return {"kind": "video", "playing": target}

    async def stage(self, upload: Path) -> dict[str, Any]:
        """Copy an upload into the shared volume so other tools can reach it."""
        dest = self._s.upload_dir / upload.name
        if upload.resolve() != dest.resolve():
            shutil.copy2(upload, dest)
        return {"staged": str(dest)}
