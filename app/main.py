"""Application assembly."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__

from .adblink import (
    AdbClient,
    AdbError,
    AdbServerDown,
    AdbTimeout,
    CommandForbidden,
    DeviceOffline,
    Probe,
)
from .api import Ctx, router
from .config import get_settings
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
from .domains.observe import _extract_icon, read_apk_info

WEB_DIR = Path(__file__).parent / "web"
log = logging.getLogger("tvagent")


async def _label_warmup(ctx: Ctx) -> None:
    """Resolve app labels once the TV is reachable, then stop.

    First run pulls one APK per installed app; subsequent boots hit the cache
    and return immediately.
    """
    while not ctx.probe.state.online:
        await asyncio.sleep(10)
    try:
        result = await ctx.labels.refresh()
        log.info("label warmup: %s resolved, %s failed", result["resolved"], len(result["failed"]))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - warmup is best effort
        log.warning("label warmup failed: %s", exc)


_UPLOAD_SWEEP_INTERVAL = 600.0


async def _queue_worker(ctx: Ctx, wakeup: asyncio.Event) -> None:
    """Drain queued jobs, waking immediately on enqueue or device.online."""
    last_sweep = 0.0
    probe_queue = ctx.probe.subscribe()

    async def _watch_online() -> None:
        while True:
            event = await probe_queue.get()
            if event.get("kind") == "device.online":
                wakeup.set()

    watcher = asyncio.create_task(_watch_online(), name="queue_online_wakeup")
    try:
        while True:
            try:
                while ctx.probe.state.online and await _run_next_job(ctx):
                    pass
                await ctx.updater.resume_transfers()
                now = time.time()
                if now - last_sweep >= _UPLOAD_SWEEP_INTERVAL:
                    last_sweep = now
                    removed = await _sweep_uploads(ctx)
                    if removed:
                        log.info("removed %s expired upload(s)", removed)
                    pruned = await ctx.store.prune_history()
                    if pruned["events_deleted"] or pruned["jobs_deleted"]:
                        log.info(
                            "pruned history: %s event(s), %s job(s)",
                            pruned["events_deleted"],
                            pruned["jobs_deleted"],
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("queue processing failed")
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            wakeup.clear()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        ctx.probe.unsubscribe(probe_queue)


async def _run_next_job(ctx: Ctx) -> bool:
    job = await ctx.store.claim_next()
    if not job:
        return False
    event: dict[str, Any] = {"id": job["id"], "kind": job["kind"]}
    if job["payload"].get("name"):
        event["name"] = job["payload"]["name"]
    ctx.probe.publish(
        {"kind": "job.updated", "ts": time.time(), "job_id": job["id"], "status": "running"}
    )
    apk = Path(job["payload"]["path"])
    try:
        if job["kind"] != "install":
            raise ValueError(f"unknown job kind {job['kind']}")
        info = await asyncio.to_thread(read_apk_info, apk)
        event["package"] = info.package
        if info.label:
            event["label"] = info.label
        if info.version:
            event["version"] = info.version
        already_installed = False
        if job["attempts"] > 1:
            code = await ctx.deployer.installed_code(info.package)
            if code is not None and code > info.version_code:
                raise ValueError(f"{info.package} already has a newer version ({code})")
            already_installed = code == info.version_code
        result: dict[str, Any] = {}
        if not already_installed:
            result = await ctx.deployer.install(apk)
        # Reuse already-parsed icon candidates from the first aapt pass instead of running aapt twice.
        if info.icon_candidates:
            icon_dest = ctx.settings.icons_dir / f"{info.package}.png"
            await asyncio.to_thread(_extract_icon, apk, list(info.icon_candidates), icon_dest)
        await ctx.store.upsert_app(info.package, info.label, info.version)
    except Exception as exc:  # noqa: BLE001 - surfaced through /api/jobs
        if isinstance(exc, (DeviceOffline, AdbServerDown, AdbTimeout)) and job["attempts"] < 3:
            await ctx.store.finish(job["id"], "pending", str(exc)[:500])
            ctx.probe.publish(
                {
                    "kind": "job.updated",
                    "ts": time.time(),
                    "job_id": job["id"],
                    "status": "pending",
                    "error": str(exc)[:300],
                }
            )
            return True
        await ctx.store.finish(job["id"], "failed", str(exc)[:500])
        await ctx.store.add_event("job.failed", {**event, "error": str(exc)[:300]})
        ctx.probe.publish(
            {
                "kind": "job.updated",
                "ts": time.time(),
                "job_id": job["id"],
                "status": "failed",
                "error": str(exc)[:300],
            }
        )
        return True
    await ctx.store.finish(job["id"], "done", warning=result.get("warning"))
    if result.get("warning"):
        event["warning"] = result["warning"]
        await ctx.store.add_event(
            "verifier.disabled",
            {"job_id": job["id"], "warning": result["warning"]},
        )
        await ctx.notifier.notify(
            "verifier.disabled",
            "严重告警：系统安装器未恢复",
            f"安装任务 #{job['id']} 完成后安装器未恢复：{result['warning']}",
            data={"job_id": job["id"], "warning": result["warning"]},
        )
    if job["payload"].get("unique_upload"):
        try:
            apk.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not remove completed upload %s: %s", apk, exc)
    await ctx.store.add_event("job.done", event)
    ctx.probe.publish(
        {
            "kind": "job.updated",
            "ts": time.time(),
            "job_id": job["id"],
            "status": "done",
            "warning": result.get("warning"),
        }
    )
    return True


async def _sweep_uploads(ctx: Ctx) -> int:
    """Delete uploads no job references and older than the retention window."""
    referenced = await ctx.store.active_upload_paths()
    cutoff = time.time() - ctx.settings.upload_ttl_hours * 3600
    removed = 0
    for apk in ctx.settings.upload_dir.iterdir():
        if apk.suffix not in (".apk", ".part"):
            continue
        try:
            if apk.suffix == ".apk" and str(apk) in referenced:
                continue
            if apk.stat().st_mtime > cutoff:
                continue
            apk.unlink()
            removed += 1
        except OSError:
            continue
    return removed


async def _sleep_worker(ctx: Ctx) -> None:
    """Put the TV to sleep once a day at the configured HH:MM.

    It cannot wake it again: standby drops Wi-Fi and adb goes with it.
    """
    last_day = (await ctx.store.get_kv("sleep_last_day")) or ""
    while True:
        await asyncio.sleep(20)
        target = ctx.settings.sleep_at.strip()
        if not target:
            continue
        try:
            hour, minute = (int(part) for part in target.split(":"))
        except ValueError:
            continue
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if (now.hour, now.minute) != (hour, minute) or last_day == today:
            continue
        if not ctx.probe.state.online:
            continue
        try:
            await ctx.controller.screen(False)
            last_day = today
            await ctx.store.set_kv("sleep_last_day", today)
            await ctx.store.add_event("device.sleep", {"at": time.time(), "schedule": target})
            log.info("scheduled sleep at %s", target)
        except Exception as exc:  # noqa: BLE001 - retry on the next tick
            log.warning("scheduled sleep failed: %s", exc)


async def _verifier_watch(ctx: Ctx) -> None:
    """Persist device presence transitions and check verifier state on online."""
    queue = ctx.probe.subscribe()
    try:
        while True:
            event = await queue.get()
            kind = event.get("kind")
            if kind in ("device.online", "device.offline"):
                state = event.get("state") or {}
                await ctx.store.add_event(
                    kind,
                    {
                        "reason": state.get("reason"),
                        "adb_state": state.get("adb_state"),
                    },
                )
            if kind != "device.online":
                continue
            try:
                disabled = await ctx.deployer.disabled_verifiers()
            except Exception as exc:  # noqa: BLE001 - best-effort online check
                log.debug("verifier online check skipped: %s", exc)
                continue
            if disabled:
                log.warning("stock installer left disabled on TV: %s", ", ".join(disabled))
                await ctx.store.add_event("verifier.disabled", {"packages": disabled})
                await ctx.notifier.notify(
                    "verifier.disabled",
                    "严重告警：检测到系统安装器处于禁用状态",
                    f"以下安装器被禁用，请在系统页点击恢复：{', '.join(disabled)}",
                    data={"packages": disabled},
                    dedupe_key=f"verifier:{','.join(sorted(disabled))}",
                )
    finally:
        ctx.probe.unsubscribe(queue)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    store = Store(settings.data_dir / "state.db")
    await store.open()
    await store.recover_running()
    saved_sleep_at = await store.get_kv("sleep_at")
    if saved_sleep_at is not None:
        settings.sleep_at = saved_sleep_at

    adb = AdbClient(settings)
    probe = Probe(settings, adb)
    notifier = Notifier(settings)
    logcat = LogcatPump(settings, adb, probe)
    deployer = Deployer(settings, adb, probe)
    updater = Updater(settings, adb, probe, store, deployer, notifier)
    snapshots = SnapshotManager(settings, adb, probe, store, deployer)

    ctx = Ctx(
        settings=settings,
        adb=adb,
        probe=probe,
        observer=Observer(settings, adb, probe),
        controller=Controller(settings, adb, probe),
        deployer=deployer,
        pusher=Pusher(settings, adb, probe),
        logcat=logcat,
        labels=Labels(settings, adb, probe, store),
        updater=updater,
        repairer=Repairer(settings, adb, probe, deployer, notifier),
        apps=AppManager(settings, adb, probe, store),
        snapshots=snapshots,
        notifier=notifier,
        store=store,
    )
    app.state.ctx = ctx
    wakeup = asyncio.Event()
    app.state.queue_wakeup = wakeup

    verifier_watch = asyncio.create_task(_verifier_watch(ctx), name="verifier_watch")
    await probe.start()
    await logcat.start()
    await updater.start()
    worker = asyncio.create_task(_queue_worker(ctx, wakeup), name="queue")
    warmup = asyncio.create_task(_label_warmup(ctx), name="labels")
    sleeper = asyncio.create_task(_sleep_worker(ctx), name="sleep")

    try:
        yield
    finally:
        warmup.cancel()
        worker.cancel()
        sleeper.cancel()
        verifier_watch.cancel()
        await asyncio.gather(warmup, worker, sleeper, verifier_watch, return_exceptions=True)
        await updater.stop()
        await logcat.stop()
        await probe.stop()
        await notifier.close()
        await store.close()


app = FastAPI(title="tvagent", version=__version__, lifespan=lifespan)


def _fail(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


@app.exception_handler(DeviceOffline)
async def _offline(_: Request, exc: DeviceOffline) -> JSONResponse:
    return _fail(503, str(exc))


@app.exception_handler(AdbServerDown)
async def _server_down(_: Request, exc: AdbServerDown) -> JSONResponse:
    return _fail(503, str(exc))


@app.exception_handler(AdbTimeout)
async def _timeout(_: Request, exc: AdbTimeout) -> JSONResponse:
    return _fail(504, str(exc))


@app.exception_handler(CommandForbidden)
async def _forbidden(_: Request, exc: CommandForbidden) -> JSONResponse:
    return _fail(400, str(exc))


@app.exception_handler(AdbError)
async def _adb_error(_: Request, exc: AdbError) -> JSONResponse:
    return _fail(502, str(exc))


@app.exception_handler(ValueError)
async def _bad_request(_: Request, exc: ValueError) -> JSONResponse:
    return _fail(400, str(exc))


@app.exception_handler(NotImplementedError)
async def _not_impl(_: Request, exc: NotImplementedError) -> JSONResponse:
    return _fail(501, str(exc))


app.include_router(router)


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    """Unauthenticated liveness probe for Docker healthcheck."""
    return {"ok": True}


_ASSET_VERSION_RE = re.compile(r'((?:href|src)="/(?:style\.css|app\.js))\?v=[^"]*"')


def _render_index_html() -> str:
    raw = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    return _ASSET_VERSION_RE.sub(rf'\1?v={__version__}"', raw)


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def index_page() -> HTMLResponse:
    """Serve index.html with static asset cache-busting synced to __version__."""
    return HTMLResponse(
        content=_render_index_html(),
        headers={"Cache-Control": "no-cache"},
    )


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")


@app.middleware("http")
async def _timing(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["x-elapsed-ms"] = f"{(time.perf_counter() - started) * 1000:.0f}"
    return response
