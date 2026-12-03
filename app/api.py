"""HTTP surface. Thin: parse, delegate to a domain service, map errors."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from uuid import uuid4
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .adblink import AdbClient, Probe
from .adblink.safe import valid_package, validate_source_url
from .config import Settings
from .domains import (
    AppManager,
    Controller,
    Deployer,
    Labels,
    LogcatPump,
    Observer,
    Pusher,
    Repairer,
    SnapshotManager,
    Updater,
)
from .notify import Notifier
from .store import Store
from .domains.updates import installed_release, matching_transfer, subscription_has_update


@dataclass
class Ctx:
    settings: Settings
    adb: AdbClient
    probe: Probe
    observer: Observer
    controller: Controller
    deployer: Deployer
    pusher: Pusher
    logcat: LogcatPump
    labels: Labels
    updater: Updater
    repairer: Repairer
    apps: AppManager
    snapshots: SnapshotManager
    notifier: Notifier
    store: Store


def ctx(request: Request) -> Ctx:
    return request.app.state.ctx


async def require_token(request: Request) -> None:
    settings: Settings = request.app.state.ctx.settings
    if not settings.api_token:
        return
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
    supplied = supplied or request.query_params.get("token", "")
    if not secrets.compare_digest(supplied, settings.api_token):
        raise HTTPException(status_code=401, detail="bad or missing token")


router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])


# -- models ---------------------------------------------------------------
class TextIn(BaseModel):
    value: str = Field(max_length=256)


class LaunchIn(BaseModel):
    package: str


class HomeIn(BaseModel):
    component: str


class PushIn(BaseModel):
    kind: str
    src: str


class ScreenIn(BaseModel):
    on: bool


class TapIn(BaseModel):
    x: int = Field(ge=0, le=7680)
    y: int = Field(ge=0, le=4320)


class VolumeIn(BaseModel):
    level: int = Field(ge=0, le=200)
    stream: int = 3


class SnapshotCreateIn(BaseModel):
    name: str = Field(default="", max_length=120)


class SnapshotRestoreIn(BaseModel):
    sections: list[str]


class SourceIn(BaseModel):
    package: str
    kind: str = "github"
    spec: str
    asset_pattern: str = ""
    version_regex: str = ""
    include_prerelease: bool = False
    auto_install: bool = False


class SourcePatch(BaseModel):
    package: str | None = None
    kind: str | None = None
    spec: str | None = None
    asset_pattern: str | None = None
    version_regex: str | None = None
    include_prerelease: bool | None = None
    auto_install: bool | None = None
    enabled: bool | None = None


# -- health / status ------------------------------------------------------
@router.get("/health")
async def health(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return {
        "ok": True,
        "adb_server": await c.adb.server_alive(),
        "device": c.probe.state.as_dict(),
        "version": c.settings.version,
    }


@router.get("/status")
async def status(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    if not c.probe.state.online:
        return {"online": False, "reason": c.probe.state.reason}
    return await c.observer.snapshot()


# -- observe --------------------------------------------------------------
@router.get("/screenshot")
async def screenshot(
    c: Ctx = Depends(ctx), width: int = 1280, raw: bool = False, fresh: bool = False
) -> Response:
    payload, mime = await c.observer.screenshot(
        width=max(0, min(width, 3840)), raw=raw, fresh=fresh
    )
    headers = {"Cache-Control": "no-store"}
    if c.observer.last_frame_size:
        headers["X-Device-Width"] = str(c.observer.last_frame_size[0])
        headers["X-Device-Height"] = str(c.observer.last_frame_size[1])
    return Response(
        content=payload,
        media_type=mime,
        headers=headers,
    )


@router.get("/apps")
async def apps(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    """Installed third-party apps with labels resolved from their APKs.

    Labels come from cache. A package whose label is still unknown returns
    ``label: null`` so the client can fall back to the package name while the
    sweep fills it in.
    """
    installed = await c.observer.apps()
    labels = await c.store.app_labels()
    versions = await c.store.app_versions()
    icons_dir = c.settings.icons_dir
    items = [
        {
            "package": item["package"],
            "label": labels.get(item["package"]),
            "version": versions.get(item["package"]),
            "disabled": bool(item.get("disabled", False)),
            "icon": (icons_dir / f"{item['package']}.png").is_file(),
        }
        for item in installed
    ]
    items.sort(key=lambda item: (item["label"] or "~").lower())
    missing = sum(1 for item in items if not item["label"])
    return {"apps": items, "total": len(items), "missing_labels": missing}


@router.get("/apps/{package}/icon")
async def app_icon(package: str, c: Ctx = Depends(ctx)) -> Response:
    pkg = valid_package(package)
    icon_path = c.settings.icons_dir / f"{pkg}.png"
    if not icon_path.is_file():
        raise HTTPException(404, "icon not cached")
    data = await asyncio.to_thread(icon_path.read_bytes)
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.post("/apps/refresh")
async def apps_refresh(c: Ctx = Depends(ctx), force: bool = False) -> dict[str, Any]:
    """Pull APKs and (re)resolve labels. Slow on first run, cached after."""
    return await c.labels.refresh(force=force)


@router.get("/logs")
async def logs(c: Ctx = Depends(ctx), needle: str = "", package: str = "", limit: int = 200):
    lines = await c.logcat.search(needle=needle, package=package, limit=min(limit, 2000))
    return {"count": len(lines), "lines": lines}


@router.get("/logs/tail")
async def logs_tail(c: Ctx = Depends(ctx), lines: int = 200) -> dict[str, Any]:
    """Most recent logcat lines, straight from the device buffer."""
    items = await c.logcat.tail(lines=lines)
    return {"count": len(items), "lines": items}


@router.get("/events/history")
async def events_history(c: Ctx = Depends(ctx), limit: int = 50) -> dict[str, Any]:
    """Recent persisted events (online/offline, installs, updates, sleep, alerts)."""
    items = await c.store.recent_events(limit=max(1, min(limit, 200)))
    missing_job_ids = [
        int(item["payload"]["id"])
        for item in items
        if item["kind"] in ("job.done", "job.failed")
        and isinstance(item["payload"].get("id"), int)
        and not item["payload"].get("name")
    ]
    jobs_map = await c.store.jobs_by_ids(missing_job_ids) if missing_job_ids else {}
    needs_labels = any(
        item["payload"].get("package") and not item["payload"].get("label")
        for item in items
    )
    labels_map = await c.store.app_labels() if needs_labels else {}
    for item in items:
        payload = item["payload"]
        if item["kind"] in ("job.done", "job.failed"):
            jid = payload.get("id")
            if isinstance(jid, int) and jid in jobs_map:
                job = jobs_map[jid]
                if not payload.get("name") and job["payload"].get("name"):
                    payload["name"] = job["payload"]["name"]
                if not payload.get("warning") and job.get("warning"):
                    payload["warning"] = job["warning"]
                if not payload.get("error") and job.get("error"):
                    payload["error"] = job["error"]
        pkg = payload.get("package")
        if pkg and not payload.get("label") and pkg in labels_map:
            payload["label"] = labels_map[pkg]
    return {"events": items, "count": len(items)}


@router.get("/events")
async def events(request: Request, c: Ctx = Depends(ctx)) -> StreamingResponse:
    queue = c.probe.subscribe()

    async def stream():
        try:
            yield f"data: {json.dumps({'kind': 'hello', 'ts': time.time(), 'state': c.probe.state.as_dict()})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    # Comment frame keeps intermediaries from closing an idle SSE.
                    yield ": keepalive\n\n"
        finally:
            c.probe.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# -- control --------------------------------------------------------------
@router.post("/key/{name}")
async def key(name: str, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.key(name)


@router.post("/text")
async def text(body: TextIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.text(body.value)


@router.post("/launch")
async def launch(body: LaunchIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.launch(body.package)


@router.post("/screen")
async def screen(body: ScreenIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.screen(body.on)


@router.post("/tap")
async def tap(body: TapIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.tap(body.x, body.y)


@router.post("/volume")
async def volume(body: VolumeIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.controller.set_volume(body.level, body.stream)


# -- apps -----------------------------------------------------------------
@router.post("/apps/{package}/uninstall")
async def app_uninstall(package: str, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.apps.uninstall(package)


@router.post("/apps/{package}/enable")
async def app_enable(
    package: str, enabled: bool = True, c: Ctx = Depends(ctx)
) -> dict[str, Any]:
    return await c.apps.set_enabled(package, enabled)


@router.post("/apps/{package}/clear")
async def app_clear(package: str, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.apps.clear_data(package)


@router.post("/apps/{package}/force-stop")
async def app_force_stop(package: str, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.apps.force_stop(package)


# -- deploy ---------------------------------------------------------------
@router.post("/install")
async def install(
    request: Request,
    file: UploadFile = File(...),
    queue: bool = False,
    c: Ctx = Depends(ctx),
) -> dict[str, Any]:
    """Store the upload, then let the job worker install it.

    Installation takes 10-30 seconds and the TV can go to sleep mid-way, so it
    never runs inside the request. The client polls /api/jobs for the outcome.
    """
    if not file.filename or not file.filename.lower().endswith(".apk"):
        raise HTTPException(400, "an .apk file is required")

    dest = c.settings.upload_dir / f"{uuid4().hex}.apk"
    partial = dest.with_suffix(".part")
    max_bytes = max(1, c.settings.max_upload_mb) * 1024 * 1024
    size = 0
    header_buf = bytearray()
    header_checked = False
    handle = await asyncio.to_thread(partial.open, "xb")
    try:
        while chunk := await file.read(1024 * 1024):
            if not header_checked:
                header_buf.extend(chunk[: 4 - len(header_buf)])
                if len(header_buf) == 4:
                    header_checked = True
                    if bytes(header_buf) != b"PK\x03\x04":
                        raise HTTPException(400, "file is not a valid APK/ZIP archive")
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(
                    413, f"APK exceeds maximum upload size ({c.settings.max_upload_mb} MB)"
                )
            await asyncio.to_thread(handle.write, chunk)
        await asyncio.to_thread(handle.close)
        handle = None
        if size == 0:
            raise HTTPException(400, "empty upload")
        if not header_checked:
            raise HTTPException(400, "file is not a valid APK/ZIP archive")
        await asyncio.to_thread(partial.replace, dest)
    finally:
        if handle is not None:
            await asyncio.to_thread(handle.close)
        partial.unlink(missing_ok=True)

    if not c.probe.state.online and not queue:
        dest.unlink(missing_ok=True)
        raise HTTPException(
            503, f"TV offline ({c.probe.state.reason}); retry with ?queue=true"
        )

    job_id = await c.store.enqueue(
        "install", {"path": str(dest), "name": file.filename, "unique_upload": True}
    )
    c.probe.publish(
        {"kind": "job.updated", "ts": time.time(), "job_id": job_id, "status": "pending"}
    )
    request.app.state.queue_wakeup.set()
    return {
        "queued": True,
        "job_id": job_id,
        "size": size,
        "online": c.probe.state.online,
        "reason": c.probe.state.reason,
    }


@router.post("/preset/{name}")
async def preset(name: str, package: str = "", c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.deployer.apply_preset(name, package)


@router.post("/home")
async def home(body: HomeIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.deployer.set_home(body.component)


@router.get("/presets")
async def presets() -> dict[str, Any]:
    from .domains.deploy import PRESETS

    return {"presets": {name: cmds for name, cmds in PRESETS.items()}}


# -- push -----------------------------------------------------------------
@router.post("/push")
async def push(body: PushIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.pusher.push(body.kind, body.src)


# -- device ---------------------------------------------------------------
@router.get("/device")
async def device_info(c: Ctx = Depends(ctx), refresh: bool = False) -> dict[str, Any]:
    """ABI and model, so the UI can show what 'auto' resolves to."""
    info = await c.updater.device_info(refresh=refresh)
    return {
        **info,
        "ip": c.settings.device_ip,
        "port": c.settings.device_port,
        "probe": c.probe.state.as_dict(),
    }


# -- connection health -----------------------------------------------------
class ScheduleIn(BaseModel):
    sleep_at: str = Field(default="", max_length=5)


@router.get("/schedule")
async def get_schedule(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return {"sleep_at": c.settings.sleep_at}


@router.put("/schedule")
async def put_schedule(body: ScheduleIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    """Set the daily standby time (HH:MM, empty disables it)."""
    value = body.sleep_at.strip()
    if value:
        parts = value.split(":")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise HTTPException(400, "sleep_at must be HH:MM")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise HTTPException(400, "sleep_at must be HH:MM")
        value = f"{hour:02d}:{minute:02d}"
    c.settings.sleep_at = value
    await c.store.set_kv("sleep_at", value)
    return {"sleep_at": value}


@router.get("/diagnose")
async def diagnose(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    """Per-layer connection check, safe to call any time."""
    return await c.repairer.diagnose()


@router.post("/repair")
async def repair(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    """Delegate to the host's tv_connect.sh, then re-diagnose."""
    return await c.repairer.repair()


@router.post("/repair/verifier")
async def repair_verifier(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    """Re-enable stock installer packages left disabled on the TV."""
    result = await c.deployer.restore_verifiers()
    diagnosis = await c.repairer.diagnose()
    return {**result, "diagnosis": diagnosis}


# -- update sources --------------------------------------------------------
@router.get("/sources")
async def list_sources(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    labels = await c.store.app_labels()
    versions = await c.store.app_versions()
    transfers = await c.store.transfers()
    # Installed versions come from the apps table: whatever we last read off the
    # TV. While it is asleep that number is still the last known truth, so keep
    # comparing against it and just flag that it is unverified - refusing to
    # judge at all made the whole pane useless whenever the TV was in standby.
    online = c.probe.state.online
    items = []
    for row in await c.store.list_sources():
        installed = versions.get(row["package"])
        latest = row["latest_version"]
        error = row["last_error"]
        transfer = matching_transfer(transfers.get(row["id"]), latest, row["latest_url"])
        apk_version = transfer.get("apk_version")
        available = subscription_has_update(row, latest, installed, transfer)
        delivery = None
        if transfer and (transfer["state"] != "done" or (apk_version and apk_version == installed)):
            state = transfer["state"]
            if state == "ready":
                queued = row["auto_install"] or transfer["requested"]
                state = ("queued" if online else "waiting_tv") if queued else "cached"
            delivery = {
                "state": state,
                "version": transfer["version"],
                "error": transfer["error"],
                "warning": transfer.get("warning"),
            }
        items.append(
            {
                "id": row["id"],
                "delivery": delivery,
                "package": row["package"],
                "label": labels.get(row["package"]),
                "kind": row["kind"],
                "spec": row["spec"],
                "asset_pattern": row["asset_pattern"],
                "version_regex": row["version_regex"],
                "include_prerelease": bool(row["include_prerelease"]),
                "auto_install": bool(row["auto_install"]),
                "enabled": bool(row["enabled"]),
                "installed": installed,
                "installed_tag": installed_release(row, installed),
                "installed_stale": not online,
                "latest": latest,
                "apk_version": apk_version,
                "asset": row["latest_asset"],
                "checked_at": row["checked_at"],
                "error": error,
                "update_available": available and not error,
            }
        )
    return {
        "sources": items,
        "total": len(items),
        "rate_limit": c.updater.rate_limit(),
    }


# People paste release page URLs, not owner/repo. Accept both.
_GITHUB_SPEC = re.compile(r"github\.com[/:]([\w.-]+)/([\w.-]+)", re.IGNORECASE)


def _normalize_spec(kind: str, spec: str) -> str:
    spec = spec.strip()
    if kind == "github":
        match = _GITHUB_SPEC.search(spec)
        if match:
            repo = match.group(2)
            if repo.endswith(".git"):
                repo = repo[:-4]
            return f"{match.group(1)}/{repo}"
    return spec


@router.post("/sources")
async def add_source(body: SourceIn, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    if body.kind not in ("github", "json", "url"):
        raise HTTPException(400, "kind must be 'github', 'json' or 'url'")
    if not body.package.strip() or not body.spec.strip():
        raise HTTPException(400, "package and spec are required")
    package = valid_package(body.package)
    spec = _normalize_spec(body.kind, body.spec)
    if body.kind in ("json", "url"):
        spec = validate_source_url(spec, allow_private=c.settings.allow_private_sources)
    source_id = await c.store.add_source(
        package=package,
        kind=body.kind,
        spec=spec,
        asset_pattern=body.asset_pattern.strip(),
        version_regex=body.version_regex.strip(),
        include_prerelease=body.include_prerelease,
        auto_install=body.auto_install,
    )
    return {"id": source_id}


@router.post("/sources/check")
async def check_all_sources(c: Ctx = Depends(ctx)) -> dict[str, Any]:
    results = await c.updater.check_all()
    return {"results": results}


@router.patch("/sources/{source_id}")
async def patch_source(
    source_id: int, body: SourcePatch, c: Ctx = Depends(ctx)
) -> dict[str, Any]:
    existing = await c.store.get_source(source_id)
    if not existing:
        raise HTTPException(404, f"source {source_id} not found")
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(400, "nothing to update")
    if "kind" in fields and fields["kind"] not in ("github", "json", "url"):
        raise HTTPException(400, "kind must be 'github', 'json' or 'url'")
    if "package" in fields:
        fields["package"] = valid_package(fields["package"])
    effective_kind = fields.get("kind", existing["kind"])
    if "spec" in fields or "kind" in fields:
        raw_spec = fields.get("spec", existing["spec"])
        normalized = _normalize_spec(effective_kind, raw_spec)
        if effective_kind in ("json", "url"):
            normalized = validate_source_url(
                normalized, allow_private=c.settings.allow_private_sources
            )
        fields["spec"] = normalized
    for key in ("asset_pattern", "version_regex"):
        if key in fields:
            fields[key] = fields[key].strip()
    for key in ("include_prerelease", "auto_install", "enabled"):
        if key in fields:
            fields[key] = int(bool(fields[key]))
    async with c.updater.lock(source_id):
        await c.store.update_source(source_id, fields)
        if fields.keys() - {"auto_install", "enabled"} or fields.get("enabled") == 0:
            await c.updater.discard(source_id)
    return {"id": source_id, "updated": list(fields)}


@router.delete("/sources/{source_id}")
async def remove_source(source_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    async with c.updater.lock(source_id):
        await c.store.delete_source(source_id)
        await c.updater.discard(source_id)
    return {"deleted": source_id}


@router.post("/sources/{source_id}/check")
async def check_one_source(source_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.updater.check_and_prepare(source_id)


@router.post("/sources/{source_id}/install")
async def install_from_source(source_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.updater.install(source_id)


# -- jobs -----------------------------------------------------------------
@router.get("/jobs")
async def jobs(c: Ctx = Depends(ctx), limit: int = 50) -> dict[str, Any]:
    return {"jobs": await c.store.list_jobs(limit=min(limit, 200))}


# -- snapshots ------------------------------------------------------------
@router.get("/snapshots")
async def list_snapshots(c: Ctx = Depends(ctx), limit: int = 50) -> dict[str, Any]:
    items = await c.store.list_snapshots(limit=max(1, min(limit, 100)))
    return {"snapshots": items, "count": len(items)}


@router.post("/snapshots")
async def create_snapshot(
    body: SnapshotCreateIn | None = None, c: Ctx = Depends(ctx)
) -> dict[str, Any]:
    name = body.name if body else ""
    return await c.snapshots.create(name)


@router.get("/snapshots/{snapshot_id}")
async def get_snapshot(snapshot_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    snap = await c.store.get_snapshot(snapshot_id)
    if not snap:
        raise HTTPException(404, f"snapshot {snapshot_id} not found")
    return snap


@router.get("/snapshots/{snapshot_id}/diff")
async def diff_snapshot(snapshot_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    return await c.snapshots.diff(snapshot_id)


@router.post("/snapshots/{snapshot_id}/restore")
async def restore_snapshot(
    snapshot_id: int, body: SnapshotRestoreIn, c: Ctx = Depends(ctx)
) -> dict[str, Any]:
    return await c.snapshots.restore(snapshot_id, body.sections)


@router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(snapshot_id: int, c: Ctx = Depends(ctx)) -> dict[str, Any]:
    await c.store.delete_snapshot(snapshot_id)
    return {"deleted": snapshot_id}
