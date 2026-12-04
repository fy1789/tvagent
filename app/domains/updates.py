"""Update subscriptions.

A source describes where an app publishes builds and which APK inside that
release the TV should get. Downloaded packages are checked before installation.

Version comparison is deliberately loose. Real tags look like ``32.71s``,
``v1.88`` and ``1.18.2`` - none of them parse as semver. We pull the integers
out and compare them pairwise, which gets every case on this TV right.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from shlex import quote
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from ..adblink import AdbClient, AdbServerDown, AdbTimeout, DeviceOffline, Probe
from ..adblink.safe import validate_source_url
from ..config import Settings
from ..store import Store
from .deploy import Deployer
from .observe import ApkInfo, read_apk_info

log = logging.getLogger("tvagent.updates")

_VERSION_NUMBERS = re.compile(r"\d+")
_PRERELEASE = re.compile(r"[-_.]?(alpha|beta|rc|pre|dev)[-_.]?(\d*)", re.IGNORECASE)
_PRERELEASE_RANK = {
    "dev": -5,
    "alpha": -4,
    "beta": -3,
    "pre": -2,
    "rc": -1,
}
_VERSION_NAME = re.compile(r"versionName=(\S+)")


def parse_version(text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    # Cut the pre-release tail off before reading digits: "3.2.1-rc2" must not
    # yield 3.2.1.2, or it would compare as newer than the final 3.2.1.
    tail = _PRERELEASE.search(text)
    body = text[: tail.start()] if tail else text
    numbers = tuple(int(n) for n in _VERSION_NUMBERS.findall(body))
    if not numbers:
        return ()
    if tail:
        # Encode as (…, stage_rank, sequence): dev < alpha < beta < pre < rc < final (0).
        rank = _PRERELEASE_RANK.get(tail.group(1).lower(), -1)
        seq = tail.group(2)
        return numbers + (rank, int(seq) if seq else 0)
    return numbers


def has_update(latest: str | None, current: str | None) -> bool:
    """True when ``latest`` should replace ``current``.

    When both sides yield numbers they are compared segment-wise with zero
    padding, so ``32.71s`` > ``32.68`` and ``1.18`` > ``1.8``. When either side
    has no numbers (an ETag fingerprint, for instance) any difference counts.
    """
    if not latest:
        return False
    if not current:
        return True
    new, old = parse_version(latest), parse_version(current)
    if not new or not old:
        return latest != current
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def same_version(left: str | None, right: str | None) -> bool:
    """Equality that tolerates ``2.13`` vs ``2.13.0`` and a leading ``v``.

    Strict string equality made a successful install look failed whenever the
    manifest and the package disagreed on trailing zeros.
    """
    if not left or not right:
        return left == right
    a, b = parse_version(left), parse_version(right)
    if not a or not b:
        return left.strip().lower() == right.strip().lower()
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) == b + (0,) * (width - len(b))


def matching_transfer(transfer: dict | None, version: str | None, url: str | None) -> dict:
    if transfer and (transfer["version"], transfer["url"]) == (version, url):
        return transfer
    return {}


def installed_release(source: dict, installed: str | None) -> str | None:
    if installed and installed == source["tag_device_version"]:
        return source["installed_tag"]
    return None


def subscription_has_update(source: dict, latest: str | None, installed: str | None, transfer: dict) -> bool:
    if source["kind"] == "github":
        tag = installed_release(source, installed)
        if tag and latest and latest != tag:
            # Distinct published tags can have the same numeric parts (e.g. 1.2a and 1.2b).
            return has_update(latest, tag) or not has_update(tag, latest)
        return has_update(latest, tag or installed)
    return has_update(transfer.get("apk_version") or latest, installed)


def pick_asset(
    assets: list[dict[str, Any]], pattern: str, abis: list[str]
) -> tuple[dict[str, Any] | None, bool]:
    """Choose which release asset to download.

    Returns ``(asset, ambiguous)``. ``ambiguous`` is True when the release has
    several APKs and nothing told us which one fits - the caller should surface
    the alternatives instead of pretending the first pick is correct.

    Order: an explicit regex wins, then a filename matching any ABI the device
    reports (most specific first, so a 64-bit build beats the 32-bit fallback
    the device also supports), then a universal build, then a single APK.
    """
    apks = [a for a in assets if str(a.get("name", "")).lower().endswith(".apk")]
    if not apks:
        return None, False

    if pattern:
        try:
            explicit = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"asset_pattern is not a valid regex: {exc}") from exc
        for asset in apks:
            if explicit.search(asset["name"]):
                return asset, False

    # LocalSend writes "arm64v8", SmartTube writes "arm64-v8a"; normalise both.
    # A device that runs arm64 also lists armeabi-v7a in its abilist, so walk the
    # whole list rather than only the primary ABI - otherwise a release that
    # ships 32-bit only looks unmatchable even though the device can run it.
    tokens: list[str] = []
    for abi in abis:
        if abi and abi not in tokens:
            tokens.append(abi)
        family = abi.split("-")[0] if abi else ""
        if family and family not in tokens:
            tokens.append(family)
    tokens.append("universal")

    for token in tokens:
        needle = token.lower().replace("-", "").replace("_", "")
        if not needle:
            continue
        for asset in apks:
            name = asset["name"].lower().replace("-", "").replace("_", "")
            if needle in name:
                return asset, False

    if len(apks) == 1:
        return apks[0], False
    return apks[0], True


class Updater:
    def __init__(
        self,
        settings: Settings,
        adb: AdbClient,
        probe: Probe,
        store: Store,
        deployer: Deployer,
        notifier: Any = None,
    ) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._store = store
        self._deployer = deployer
        self._notifier = notifier
        self._abi = ""
        self._info: dict[str, Any] | None = None
        self._task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._http: httpx.AsyncClient | None = None
        self._busy = False
        self._locks: dict[int, asyncio.Lock] = {}
        self._seen_available: set[str] = set()
        # Unix ts until which GitHub refuses us. Set on a 403 so the UI can
        # explain the gap instead of showing three identical red errors.
        self._rate_limited_until = 0.0

    # -- lifecycle ---------------------------------------------------------
    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(connect=20.0, read=60.0, write=60.0, pool=20.0),
                # Redirects are handled hop-by-hop in _request_safe/_stream_safe so
                # every redirect Location is re-validated against SSRF rules.
                "follow_redirects": False,
            }
            if self._s.http_proxy.strip():
                kwargs["proxy"] = self._s.http_proxy.strip()
            self._http = httpx.AsyncClient(**kwargs)
        return self._http

    @staticmethod
    def _strip_auth_on_cross_origin(
        headers: dict[str, str], prev_url: str, next_url: str
    ) -> dict[str, str]:
        if not headers:
            return {}
        p1, p2 = urlparse(prev_url), urlparse(next_url)
        if (p1.scheme, p1.hostname, p1.port) == (p2.scheme, p2.hostname, p2.port):
            return dict(headers)
        return {k: v for k, v in headers.items() if k.lower() != "authorization"}

    async def _request_safe(
        self,
        method: str,
        url: str,
        *,
        validate_ssrf: bool,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 20.0,
        max_redirects: int = 5,
    ) -> httpx.Response:
        client = self._client()
        current_url = url
        current_method = method
        current_headers = dict(headers or {})
        current_params = params

        for _ in range(max_redirects + 1):
            if validate_ssrf:
                current_url = validate_source_url(
                    current_url,
                    allow_private=self._s.allow_private_sources,
                    resolve_dns=True,
                )
            response = await client.request(
                current_method,
                current_url,
                headers=current_headers,
                params=current_params,
                timeout=timeout,
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return response
                next_url = urljoin(current_url, location)
                await response.aclose()
                current_headers = self._strip_auth_on_cross_origin(
                    current_headers, current_url, next_url
                )
                if response.status_code == 303 and current_method not in ("GET", "HEAD"):
                    current_method = "GET"
                current_url = next_url
                current_params = None
                continue
            return response
        raise ValueError(f"too many redirects (>{max_redirects})")

    @asynccontextmanager
    async def _stream_safe(
        self,
        method: str,
        url: str,
        *,
        validate_ssrf: bool,
        headers: dict[str, str] | None = None,
        timeout: float = 600.0,
        max_redirects: int = 5,
    ):
        client = self._client()
        current_url = url
        current_headers = dict(headers or {})

        for _ in range(max_redirects + 1):
            if validate_ssrf:
                current_url = validate_source_url(
                    current_url,
                    allow_private=self._s.allow_private_sources,
                    resolve_dns=True,
                )
            async with client.stream(
                method, current_url, headers=current_headers, timeout=timeout
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if location:
                        next_url = urljoin(current_url, location)
                        current_headers = self._strip_auth_on_cross_origin(
                            current_headers, current_url, next_url
                        )
                        current_url = next_url
                        continue
                yield response
                return
        raise ValueError(f"too many redirects (>{max_redirects})")

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(done_task: asyncio.Task) -> None:
            self._bg_tasks.discard(done_task)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    log.warning("background update task failed: %s", exc)

        task.add_done_callback(_done)
        return task

    async def drain_background(self) -> None:
        """Wait for all active background delivery tasks (useful for tests)."""
        while self._bg_tasks:
            tasks = list(self._bg_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    def _emit_transfer(
        self,
        source_id: int,
        state: str,
        *,
        version: str | None = None,
        error: str | None = None,
        warning: str | None = None,
    ) -> None:
        publish = getattr(self._probe, "publish", None)
        if callable(publish):
            publish(
                {
                    "kind": "transfer.updated",
                    "ts": time.time(),
                    "source_id": source_id,
                    "delivery": {
                        "state": state,
                        "version": version,
                        "error": error,
                        "warning": warning,
                    },
                }
            )

    def _apply_github_mirror(self, url: str) -> str:
        mirror = self._s.github_mirror.strip()
        if not mirror:
            return url
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in (
            "github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        ):
            return f"{mirror.rstrip('/')}/{url}"
        return url

    async def start(self) -> None:
        if not self._s.update_check_enabled:
            return
        self._task = asyncio.create_task(self._loop(), name="updates")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()
        if self._http is not None:
            http, self._http = self._http, None
            aclose = getattr(http, "aclose", None)
            if callable(aclose):
                await aclose()

    async def _loop(self) -> None:
        # First pass runs a few minutes after boot so it does not compete with
        # the label sweep, which also pulls from the network and the device.
        await asyncio.sleep(180)
        while True:
            try:
                # Skip the sweep entirely while GitHub is refusing us; retrying
                # every hour just churns last_error on every source.
                await self.check_all(auto=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                log.warning("update sweep failed: %s", exc)
            await asyncio.sleep(max(0.5, self._s.update_check_hours) * 3600)

    # -- helpers -----------------------------------------------------------
    async def device_info(self, refresh: bool = False) -> dict[str, Any]:
        """ABI and model, read once and cached.

        The ABI decides which release asset is picked, so the UI shows it
        instead of asking the user to type it by hand.
        """
        if not self._probe.state.online:
            # Cached model/ABI are still worth showing, but "online" must follow
            # the probe - a sleeping TV is not online just because we saw it once.
            known = self._info or {}
            return {
                "online": False,
                "abi": self._abi or "arm64-v8a",
                "model": known.get("model"),
                "android": known.get("android"),
                "abilist": known.get("abilist") or [],
            }
        if self._info and not refresh:
            return self._info

        try:
            raw = await self._adb.shell(
                "getprop ro.product.cpu.abi; getprop ro.product.model; "
                "getprop ro.build.version.release; getprop ro.product.cpu.abilist",
                timeout=15,
            )
        except Exception:  # noqa: BLE001 - informational only
            return {"online": True, "abi": self._abi or "arm64-v8a", "model": None, "android": None}

        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        while len(lines) < 4:
            lines.append("")
        self._abi = lines[0] or "arm64-v8a"
        self._info = {
            "online": True,
            "abi": self._abi,
            "model": lines[1] or None,
            "android": lines[2] or None,
            "abilist": [item for item in lines[3].split(",") if item],
        }
        return self._info

    async def _device_abi(self) -> str:
        return str((await self.device_info()).get("abi") or "arm64-v8a")

    async def package_version(self, package: str) -> tuple[str | None, str | None]:
        """Return ``(versionName, unavailable_reason)``.

        ``(None, None)`` means the package is genuinely not installed. Any other
        reason means we could not tell - and a sleeping TV is not the same as a
        missing app. Callers must not turn that into "update available".
        """
        if not self._probe.state.online:
            return None, f"device offline ({self._probe.state.reason})"
        try:
            raw = await self._adb.shell(
                f"dumpsys package {quote(package)} | grep -m1 -E 'versionName=|Unable to find package'",
                timeout=25,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as a reason, not a crash
            return None, f"shell failed: {exc}"
        match = _VERSION_NAME.search(raw)
        if match:
            return match.group(1), None
        if "Unable to find package" in raw:
            return None, None
        return None, "versionName not reported by dumpsys"

    async def device_version(self, package: str) -> str | None:
        version, _ = await self.package_version(package)
        return version

    def _github_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json"}
        if self._s.github_token:
            headers["Authorization"] = f"Bearer {self._s.github_token}"
        return headers

    def rate_limit(self) -> dict[str, Any]:
        """Current GitHub throttle state, for the UI banner."""
        left = self._rate_limited_until - time.time()
        if left <= 0:
            return {"limited": False, "reset_at": None, "retry_in_seconds": 0}
        return {
            "limited": True,
            "reset_at": self._rate_limited_until,
            "retry_in_seconds": int(left),
        }

    # -- checking ----------------------------------------------------------
    async def _check_github(self, source: dict[str, Any]) -> tuple[str, str, str]:
        repo = source["spec"]
        response = await self._request_safe(
            "GET",
            f"https://api.github.com/repos/{repo}/releases",
            validate_ssrf=False,
            headers=self._github_headers(),
            params={"per_page": 15},
            timeout=20,
        )
        if response.status_code == 404:
            raise RuntimeError(f"repo not found: {repo}")
        if response.status_code == 403:
            body = response.text.lower()
            remaining = response.headers.get("x-ratelimit-remaining", "")
            reset = response.headers.get("x-ratelimit-reset", "")
            # GitHub has two limits and both answer 403 with remaining=0 in
            # some cases. The burst limiter only needs a short pause, while
            # the hourly one is dead until the window rolls over. Tell them
            # apart by the body before treating the source as blocked.
            burst = "secondary rate limit" in body or "abuse" in body
            if not burst and remaining.isdigit() and int(remaining) > 0:
                burst = True
            if burst:
                self._rate_limited_until = time.time() + 60
                raise RuntimeError("GitHub burst limit hit, retrying in a minute")
            if reset.isdigit():
                self._rate_limited_until = float(reset)
                when = datetime.fromtimestamp(int(reset)).strftime("%H:%M")
                raise RuntimeError(f"GitHub rate limit hit, resets at {when}")
            self._rate_limited_until = time.time() + 3600
            raise RuntimeError("GitHub rate limit hit (anonymous quota is 60/hour)")
        response.raise_for_status()
        releases = response.json()

        info = await self.device_info()
        abis = [a for a in (info.get("abilist") or []) if a] or [
            str(info.get("abi") or "arm64-v8a")
        ]
        for release in releases:
            if release.get("draft"):
                continue
            if release.get("prerelease") and not source["include_prerelease"]:
                continue
            assets = release.get("assets") or []
            asset, ambiguous = pick_asset(assets, source["asset_pattern"] or "", abis)
            if not asset:
                continue
            if ambiguous:
                # Installing the wrong variant is worse than not updating, so
                # stop and ask for an explicit pattern.
                names = ", ".join(
                    a["name"] for a in assets if str(a["name"]).lower().endswith(".apk")
                )
                raise RuntimeError(
                    f"{release.get('tag_name')}: several APKs, none names "
                    f"{' / '.join(abis)}. asset_pattern takes a variant name here "
                    f"(not an ABI). candidates: {names}"
                )
            version = release.get("tag_name") or release.get("name") or ""
            url = asset.get("url") if self._s.github_token else None
            return version, url or asset["browser_download_url"], asset["name"]

        raise RuntimeError("no published release with an .apk asset")

    async def _check_json(self, source: dict[str, Any]) -> tuple[str, str, str]:
        """Read a self-hosted release manifest.

        Convention used by most Chinese app sites:
        ``{"version": "3.3.9", "apk_url": "...", "apk_url_backup": "..."}``.
        Some manifests point ``apk_url`` at a landing page rather than the file,
        so only keys whose value actually ends in .apk are accepted.
        """
        response = await self._request_safe(
            "GET", source["spec"], validate_ssrf=True, timeout=20
        )
        response.raise_for_status()
        data = response.json()

        if not isinstance(data, dict):
            raise RuntimeError("manifest is not a JSON object")

        version = next(
            (
                str(data[key])
                for key in ("version", "tag_name", "latest", "versionName")
                if data.get(key)
            ),
            None,
        )
        if not version:
            raise RuntimeError("manifest has no version field")

        for key in ("apk_url", "download_url", "apk_url_backup", "apk_file", "url"):
            value = data.get(key)
            if isinstance(value, str) and value.lower().endswith(".apk"):
                validated = validate_source_url(
                    value,
                    allow_private=self._s.allow_private_sources,
                    resolve_dns=True,
                )
                return version, validated, Path(urlparse(validated).path).name

        raise RuntimeError("manifest has no .apk download URL")

    async def _check_url(self, source: dict[str, Any]) -> tuple[str, str, str]:
        url = source["spec"]
        response = await self._request_safe("HEAD", url, validate_ssrf=True, timeout=20)
        if response.status_code in (403, 405, 501):
            # Plenty of CDNs reject HEAD; a one-byte range GET still yields
            # the headers without pulling the whole file.
            response = await self._request_safe(
                "GET",
                url,
                validate_ssrf=True,
                headers={"Range": "bytes=0-0"},
                timeout=20,
            )
        response.raise_for_status()

        version = ""
        if source["version_regex"]:
            match = re.search(source["version_regex"], url)
            if match:
                version = match.group(1) if match.groups() else match.group(0)
        if not version:
            # No version to parse: fall back to a content fingerprint so that
            # "changed" still means something, even if it cannot be ordered.
            etag = response.headers.get("etag", "")
            modified = response.headers.get("last-modified", "")
            length = response.headers.get("content-length", "")
            version = (etag or modified or length).strip('"')[:48]
        name = Path(urlparse(url).path).name or "download.apk"
        return version, url, name

    async def check(self, source_id: int) -> dict[str, Any]:
        source = await self._store.get_source(source_id)
        if not source:
            raise ValueError(f"source {source_id} not found")

        version = url = asset = None
        error: str | None = None
        try:
            if source["kind"] == "github":
                version, url, asset = await self._check_github(source)
            elif source["kind"] == "json":
                version, url, asset = await self._check_json(source)
            elif source["kind"] == "url":
                version, url, asset = await self._check_url(source)
            else:
                raise ValueError(f"unknown kind: {source['kind']}")
        except Exception as exc:  # noqa: BLE001 - stored and surfaced to the UI
            error = str(exc)[:300] or type(exc).__name__

        await self._store.record_check(source_id, version, url, asset, error)

        current, why = await self.package_version(source["package"])
        if current:
            await self._store.upsert_app(source["package"], None, current)
        elif why is None:
            await self._store.set_app_version(source["package"], None)

        # A sleeping TV answers nothing, but the last version we read is still
        # the best evidence we have. Judge on it and mark the result unverified
        # instead of refusing to compare - that made every source look stuck.
        cached = (await self._store.app_versions()).get(source["package"])
        baseline = cached if why else current
        unverified = current is None and why is not None
        transfer = matching_transfer((await self._store.transfers()).get(source_id), version, url)
        if source["kind"] == "github" and why is None:
            tag = installed_release(source, current)
            # A user can finish a rejected ADB update with the TV's installer.
            if transfer.get("state") == "failed" and current and version:
                matches_release = current.lstrip("vV") == version.lstrip("vV")
                if tag == version or (not tag and matches_release):
                    await self.discard(source_id)
                    transfer = {}
            # Bootstrap existing installations only from a live, equivalent release.
            if not tag and current and version and not transfer and not has_update(version, current) and not has_update(current, version):
                tag = version
            if tag != source["installed_tag"]:
                source["installed_tag"] = tag
                source["tag_device_version"] = current if tag else None
                await self._store.set_release_baseline(source_id, tag, source["tag_device_version"])
        update = not error and subscription_has_update(source, version, baseline, transfer)
        return {
            "id": source_id,
            "package": source["package"],
            "kind": source["kind"],
            "installed": baseline,
            "installed_tag": installed_release(source, baseline),
            "installed_verified": not unverified,
            "latest": version,
            "apk_version": transfer.get("apk_version"),
            "asset": asset,
            "update_available": update,
            "unknown": unverified,
            "note": why,
            "auto_install": bool(source["auto_install"]),
            "error": error,
        }

    async def check_all(self, auto: bool = False) -> list[dict[str, Any]]:
        if self._busy:
            return []
        self._busy = True
        try:
            sources = [s for s in await self._store.list_sources() if s["enabled"]]
            # An automatic sweep fires again on every container start. Without a
            # floor, a morning of redeploys burns the anonymous GitHub quota.
            cooldown = 600.0 if auto else 0.0
            results = []
            for source in sources:
                if auto and source["kind"] == "github" and self.rate_limit()["limited"]:
                    continue
                checked = source["checked_at"] or 0
                if cooldown and time.time() - checked < cooldown:
                    continue
                try:
                    result = await self.check_and_prepare(source["id"], scheduled=auto)
                except Exception as exc:  # noqa: BLE001 - keep sweeping
                    result = {"id": source["id"], "package": source["package"], "error": str(exc)[:200]}
                results.append(result)
                # Space the calls out: firing several GitHub requests back to
                # back trips the burst limiter even when quota is plentiful.
                await asyncio.sleep(1.5)
            failed = sum(1 for item in results if item.get("error"))
            log.info("update sweep: %s checked, %s with errors", len(results), failed)
            return results
        finally:
            self._busy = False

    # -- installing --------------------------------------------------------
    def lock(self, source_id: int) -> asyncio.Lock:
        return self._locks.setdefault(source_id, asyncio.Lock())

    def _cache(self, source_id: int) -> Path:
        return self._s.data_dir / "downloads" / f"source-{source_id}.apk"

    def _partial_paths(self, source_id: int, url: str, version: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(f"{url}\0{version}".encode("utf-8")).hexdigest()[:16]
        base = self._s.data_dir / "downloads" / f"source-{source_id}-{digest}"
        return base.with_suffix(".part"), base.with_suffix(".part.json")

    def _clear_partials(self, source_id: int, keep: Path | None = None) -> None:
        downloads = self._s.data_dir / "downloads"
        if not downloads.is_dir():
            return
        patterns = (
            f"source-{source_id}.part",
            f"source-{source_id}-*.part",
            f"source-{source_id}-*.part.json",
        )
        keep_meta = keep.with_suffix(".part.json") if keep is not None else None
        for pattern in patterns:
            for path in downloads.glob(pattern):
                if path == keep or path == keep_meta:
                    continue
                path.unlink(missing_ok=True)

    async def discard(self, source_id: int) -> None:
        await self._store.forget_transfer(source_id)
        apk = self._cache(source_id)
        apk.unlink(missing_ok=True)
        self._clear_partials(source_id)

    async def check_and_prepare(self, source_id: int, scheduled: bool = False) -> dict[str, Any]:
        should_deliver = False
        async with self.lock(source_id):
            result = await self.check(source_id)
            if result["error"]:
                return result
            source = await self._store.get_source(source_id)
            if not source or not source["enabled"]:
                return result
            transfer = (await self._store.transfers()).get(source_id)
            if result["update_available"] and (scheduled or not self._probe.state.online):
                matched = matching_transfer(
                    transfer, source["latest_version"], source["latest_url"]
                )
                if not (
                    matched
                    and matched["state"] in ("ready", "installing", "downloading")
                ):
                    await self._store.start_transfer(
                        source_id,
                        source["latest_version"],
                        source["latest_url"],
                        requested=bool(matched.get("requested")) if matched else False,
                    )
                    self._emit_transfer(
                        source_id, "downloading", version=source["latest_version"]
                    )
                should_deliver = True
                result["delivery"] = {
                    "state": (
                        matched["state"]
                        if matched and matched["state"] in ("ready", "installing")
                        else "downloading"
                    ),
                    "version": source["latest_version"],
                }
            elif transfer and (transfer["version"], transfer["url"]) != (
                source["latest_version"], source["latest_url"]
            ):
                await self.discard(source_id)
        if should_deliver:
            self._spawn(self._background_deliver(source_id, install_if_online=scheduled))
        if scheduled and result.get("update_available"):
            latest = result.get("latest") or ""
            avail_key = f"{source_id}:{latest}"
            if avail_key not in self._seen_available:
                self._seen_available.add(avail_key)
                if len(self._seen_available) > 256:
                    self._seen_available.clear()
                    self._seen_available.add(avail_key)
                label = (await self._store.app_labels()).get(result["package"])
                await self._store.add_event(
                    "update.available",
                    {
                        "source_id": source_id,
                        "package": result["package"],
                        **({"label": label} if label else {}),
                        "installed": result.get("installed"),
                        "latest": latest,
                        "auto": bool(result.get("auto_install")),
                    },
                )
            if self._notifier:
                await self._notifier.notify(
                    "update.available",
                    f"发现新版本：{result['package']}",
                    f"{result.get('installed') or '未安装'} -> {latest}",
                    data={"source_id": source_id, "package": result["package"], "latest": latest},
                    dedupe_key=f"avail:{source_id}:{latest}",
                )
        return result

    async def _background_deliver(self, source_id: int, *, install_if_online: bool) -> None:
        async with self.lock(source_id):
            source = await self._store.get_source(source_id)
            if not source or not source["enabled"]:
                return
            transfer = (await self._store.transfers()).get(source_id)
            if not matching_transfer(transfer, source["latest_version"], source["latest_url"]):
                return
            # Avoid redownloading/reinstalling if resume_transfers() already finished this release.
            if transfer["state"] in ("done", "failed"):
                return
            try:
                if transfer["state"] != "ready" or not self._cache(source_id).is_file():
                    await self._prepare(source, transfer, requested=bool(transfer["requested"]))
                transfer = (await self._store.transfers()).get(source_id)
                if (
                    install_if_online
                    and self._probe.state.online
                    and transfer
                    and transfer["state"] == "ready"
                    and (source["auto_install"] or transfer["requested"])
                ):
                    await self._apply(source)
            except Exception as exc:  # noqa: BLE001 - persisted to transfer state
                log.warning("background delivery for source %s failed: %s", source_id, exc)

    async def _prepare(self, source: dict, transfer: dict | None, requested: bool) -> None:
        sid = source["id"]
        if matching_transfer(transfer, source["latest_version"], source["latest_url"]):
            if transfer["state"] == "done":
                return
            if requested:
                await self._store.request_transfer(sid)
            if transfer["state"] in ("ready", "installing") and self._cache(sid).is_file():
                return
            requested = requested or bool(transfer["requested"])
        await self._store.start_transfer(sid, source["latest_version"], source["latest_url"], requested)
        self._emit_transfer(sid, "downloading", version=source["latest_version"])
        try:
            await self._download(source)
            await self._store.transfer_state(sid, "ready")
            self._emit_transfer(sid, "ready", version=source["latest_version"])
        except Exception as exc:
            err_msg = str(exc)[:300]
            await self._store.transfer_state(sid, "failed", err_msg)
            self._emit_transfer(sid, "failed", version=source["latest_version"], error=err_msg)
            label = (await self._store.app_labels()).get(source["package"])
            await self._store.add_event(
                "update.failed",
                {
                    "source_id": sid,
                    "package": source["package"],
                    **({"label": label} if label else {}),
                    "version": source["latest_version"],
                    "stage": "download",
                    "auto": bool(source["auto_install"]),
                    "error": err_msg,
                },
            )
            raise ValueError(f"APK download failed: {exc}") from exc

    async def _download(self, source: dict) -> None:
        local = self._cache(source["id"])
        local.parent.mkdir(parents=True, exist_ok=True)
        partial, meta_path = self._partial_paths(
            source["id"], str(source["latest_url"] or ""), str(source["latest_version"] or "")
        )
        # Drop any stale partial belonging to another URL or version before resuming.
        self._clear_partials(source["id"], keep=partial)

        raw_url = str(source["latest_url"] or "")
        validate_ssrf = source["kind"] in ("json", "url")
        if not validate_ssrf:
            raw_url = self._apply_github_mirror(raw_url)
        target = httpx.URL(raw_url)
        headers = {}
        if (source["kind"] == "github" and target.scheme == "https"
                and target.host == "api.github.com" and target.port in (None, 443)):
            headers = {**self._github_headers(), "Accept": "application/octet-stream"}
        # Keep a partial download across failures: a 26 MB APK on a flaky link
        # used to restart from zero on every attempt.
        resume_from = partial.stat().st_size if partial.is_file() else 0
        if resume_from:
            headers["Range"] = f"bytes={resume_from}-"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    validator = meta.get("etag") or meta.get("last_modified")
                    if validator:
                        headers["If-Range"] = str(validator)
                except (OSError, ValueError):
                    pass
        async with self._stream_safe(
            "GET", raw_url, validate_ssrf=validate_ssrf, headers=headers, timeout=600
        ) as response:
            if response.status_code == 416:
                partial.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                raise ValueError("cached partial does not match the remote file")
            if resume_from and response.status_code != 206:
                # The server ignored the range (or If-Range mismatched); start fresh.
                resume_from = 0
            response.raise_for_status()
            etag = response.headers.get("etag", "").strip()
            last_modified = response.headers.get("last-modified", "").strip()
            if etag or last_modified:
                try:
                    await asyncio.to_thread(
                        meta_path.write_text,
                        json.dumps(
                            {
                                "url": source["latest_url"],
                                "version": source["latest_version"],
                                "etag": etag,
                                "last_modified": last_modified,
                            }
                        ),
                        encoding="utf-8",
                    )
                except OSError:
                    pass
            handle = await asyncio.to_thread(partial.open, "ab" if resume_from else "wb")
            try:
                async for chunk in response.aiter_bytes(1 << 16):
                    await asyncio.to_thread(handle.write, chunk)
            finally:
                await asyncio.to_thread(handle.close)
        try:
            info = await asyncio.to_thread(read_apk_info, partial)
        except ValueError:
            # A corrupt file or HTML error page must be discarded immediately,
            # otherwise the next attempt would Range-resume onto broken bytes.
            partial.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise
        if info.package != source["package"]:
            # Keep the .part on network failures so the next attempt resumes,
            # but a file for the wrong package is never worth keeping.
            partial.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise ValueError(f"expected {source['package']}, APK contains {info.package}")
        partial.replace(local)
        meta_path.unlink(missing_ok=True)

    async def install(self, source_id: int) -> dict[str, Any]:
        delivery_state = "downloading"
        delivery_version: str | None = None
        async with self.lock(source_id):
            source = await self._store.get_source(source_id)
            if not source or not source["enabled"]:
                raise ValueError("subscription missing or disabled")
            transfer = (await self._store.transfers()).get(source_id)
            same_release = bool(transfer) and (
                transfer["version"], transfer["url"]
            ) == (source["latest_version"], source["latest_url"])
            cached = same_release and transfer["state"] in ("ready", "installing") and self._cache(source_id).is_file()
            # An install can fail for reasons unrelated to the download (TV
            # offline, verifier rejection). The cached APK is still the right
            # file, so retry it directly: a fresh check would fail whenever
            # GitHub is unreachable, which is often.
            retryable = (
                same_release
                and transfer["state"] == "failed"
                and self._cache(source_id).is_file()
            )
            if retryable:
                await self._store.transfer_state(source_id, "ready", None)
                transfer = {**transfer, "state": "ready"}
                cached = True
            if not cached:
                result = await self.check(source_id)
                if result["error"] or not result["asset"]:
                    raise ValueError(result["error"] or "no APK available")
                if source["kind"] == "github" and not result["update_available"] and not result["unknown"]:
                    return {"ok": True, "already_current": True, "installed": result["installed"]}
                source = await self._store.get_source(source_id)
                await self._store.start_transfer(
                    source_id, source["latest_version"], source["latest_url"], requested=True
                )
                delivery_state = "downloading"
                delivery_version = source["latest_version"]
            else:
                await self._store.request_transfer(source_id)
                delivery_state = "queued" if self._probe.state.online else "waiting_tv"
                delivery_version = source["latest_version"]

            self._emit_transfer(source_id, delivery_state, version=delivery_version)

        self._spawn(self._background_deliver(source_id, install_if_online=True))
        return {
            "ok": True,
            "queued": True,
            "source_id": source_id,
            "requested": delivery_version,
            "delivery": {
                "state": delivery_state,
                "version": delivery_version,
                "error": None,
                "warning": None,
            },
        }

    async def resume_transfers(self) -> None:
        for sid, snapshot in (await self._store.transfers()).items():
            if snapshot["state"] not in ("ready", "downloading", "installing") or self.lock(sid).locked():
                continue
            async with self.lock(sid):
                transfer = (await self._store.transfers()).get(sid)
                if not transfer or transfer["state"] not in ("ready", "downloading", "installing"):
                    continue
                source = await self._store.get_source(sid)
                if not source or not source["enabled"]:
                    continue
                if (transfer["version"], transfer["url"]) != (source["latest_version"], source["latest_url"]):
                    await self.discard(sid)
                    continue
                try:
                    if transfer["state"] == "downloading" or not self._cache(sid).is_file():
                        await self._prepare(source, transfer, requested=bool(transfer["requested"]))
                    transfer = (await self._store.transfers()).get(sid)
                    if (
                        self._probe.state.online
                        and transfer
                        and transfer["state"] == "ready"
                        and (source["auto_install"] or transfer["requested"])
                    ):
                        await self._apply(source)
                except Exception as exc:
                    log.warning("subscription %s: %s", sid, exc)

    async def _apply(self, source: dict) -> dict[str, Any]:
        sid = source["id"]
        waiting = {"queued": True, "requested": source["latest_version"]}
        if not self._probe.state.online:
            return waiting
        local = self._cache(sid)
        warning: str | None = None
        await self._store.transfer_state(sid, "installing")
        self._emit_transfer(sid, "installing", version=source["latest_version"])
        try:
            icon_dest = self._s.icons_dir / f"{source['package']}.png"
            info = await asyncio.to_thread(read_apk_info, local, icon_out=icon_dest)
            if info.package != source["package"]:
                raise ValueError(f"expected {source['package']}, APK contains {info.package}")
            if source["kind"] == "github":
                current, why = await self.package_version(info.package)
                if why:
                    raise ValueError(f"无法读取电视上的应用版本：{why}")
                if current and not subscription_has_update(source, source["latest_version"], current, {}):
                    await self._store.upsert_app(info.package, info.label, current)
                    await self.discard(sid)
                    self._emit_transfer(sid, "done", version=source["latest_version"])
                    return {"ok": True, "already_current": True, "installed": current}
                result = await self._deployer.install(local)
                installed = await self.device_version(info.package)
                if not installed or (info.version and not same_version(installed, info.version)):
                    raise ValueError(
                        f"安装后版本校验失败，电视 {installed or '未知'}，"
                        f"APK {info.version or '未知'}"
                    )
            else:
                result, installed = await self._install_by_apk_version(local, info)
            warning = result.get("warning")
            await self._store.upsert_app(info.package, info.label, installed)
            await self._store.complete_transfer(sid, installed)
            if warning:
                # Installed fine, but the stock installer stayed disabled.
                await self._store.transfer_state(sid, "done", None, warning)
            self._emit_transfer(sid, "done", version=source["latest_version"], warning=warning)
            await self._store.add_event(
                "update.succeeded",
                {
                    "source_id": sid,
                    "package": info.package,
                    **({"label": info.label} if info.label else {}),
                    "version": installed,
                    "requested": source["latest_version"],
                    "auto": bool(source["auto_install"]),
                    **({"warning": warning} if warning else {}),
                },
            )
            if warning:
                await self._store.add_event(
                    "verifier.disabled",
                    {"package": info.package, "warning": warning},
                )
            if self._notifier:
                if warning:
                    await self._notifier.notify(
                        "verifier.disabled",
                        "严重告警：系统安装器未恢复",
                        f"更新 {info.package} 后安装器未恢复：{warning}",
                        data={"package": info.package, "warning": warning},
                    )
                await self._notifier.notify(
                    "update.succeeded",
                    f"应用更新成功：{info.label or info.package}",
                    f"{info.package} 已更新至 {installed}",
                    data={"source_id": sid, "package": info.package, "installed": installed},
                )
            log.info(
                "installed %s %s -> %s%s",
                info.package,
                source["latest_version"],
                installed,
                " (degraded)" if warning else "",
            )
        except Exception as exc:
            transfer = (await self._store.transfers())[sid]
            transient = isinstance(exc, (AdbServerDown, AdbTimeout, DeviceOffline)) or not self._probe.state.online
            if transient and transfer["attempts"] < 3:
                await self._store.transfer_state(sid, "ready", str(exc)[:300])
                self._emit_transfer(
                    sid,
                    "waiting_tv" if not self._probe.state.online else "ready",
                    version=source["latest_version"],
                    error=str(exc)[:300],
                )
                return waiting
            err_msg = str(exc)[:300]
            await self._store.transfer_state(sid, "failed", err_msg)
            self._emit_transfer(
                sid, "failed", version=source["latest_version"], error=err_msg
            )
            label = (await self._store.app_labels()).get(source["package"])
            await self._store.add_event(
                "update.failed",
                {
                    "source_id": sid,
                    "package": source["package"],
                    **({"label": label} if label else {}),
                    "version": source["latest_version"],
                    "stage": "install",
                    "auto": bool(source["auto_install"]),
                    "error": err_msg,
                },
            )
            if self._notifier:
                await self._notifier.notify(
                    "update.failed",
                    f"应用更新失败：{source['package']}",
                    err_msg,
                    data={"source_id": sid, "package": source["package"], "version": source["latest_version"]},
                )
            log.warning("install %s failed: %s", source["package"], exc)
            raise
        local.unlink(missing_ok=True)

        payload = {
            "ok": True,
            "package": source["package"],
            "installed": installed,
            "requested": source["latest_version"],
            "steps": result.get("steps", []),
        }
        if warning:
            payload["warning"] = warning
        return payload

    async def _install_by_apk_version(self, local: Path, info: ApkInfo) -> tuple[dict, str]:
        code = await self._deployer.installed_code(info.package)
        if code is not None and code > info.version_code:
            raise ValueError(f"电视版本号 {code} 高于 APK 版本号 {info.version_code}")
        installed = None
        if code == info.version_code:
            installed = await self.device_version(info.package)
            if not installed:
                raise ValueError("无法确认电视上的应用版本")
            if info.version and parse_version(installed) and parse_version(info.version) and has_update(installed, info.version):
                raise ValueError(f"电视版本 {installed} 高于 APK 版本 {info.version}")
        result = {}
        if code != info.version_code or (info.version and not same_version(installed, info.version)):
            result = await self._deployer.install(local)
            code = await self._deployer.installed_code(info.package)
            installed = await self.device_version(info.package)
        if (
            code != info.version_code
            or not installed
            or (info.version and not same_version(installed, info.version))
        ):
            raise ValueError(
                f"安装后版本校验失败，电视 {installed or '未知'} ({code})，"
                f"APK {info.version or '未知'} ({info.version_code})"
            )
        return result, installed
