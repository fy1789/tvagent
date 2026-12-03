"""Configuration snapshots and selective rollback within uid=2000 boundaries.

Captures only state that shell (uid=2000) can both read and restore safely:
default launcher, third-party package enabled/disabled state, allowlisted
system/secure/global settings (excluding any adb settings), key appops for
relevant apps, and tvagent's own update subscriptions.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..adblink import AdbClient, Probe
from ..adblink.safe import quote_arg, valid_component, valid_package, validate_source_url
from ..config import Settings
from ..store import Store
from .deploy import Deployer
from .observe import _section

# Explicit allowlist of settings safe to capture and restore under uid=2000.
# Never include any adb / usb debugging keys here.
SNAPSHOT_SETTINGS: tuple[tuple[str, str], ...] = (
    ("secure", "screensaver_components"),
    ("secure", "screensaver_enabled"),
    ("secure", "screensaver_activate_on_sleep"),
    ("secure", "default_input_method"),
    ("system", "screen_brightness"),
    ("system", "screen_off_timeout"),
    ("global", "window_animation_scale"),
    ("global", "transition_animation_scale"),
    ("global", "animator_duration_scale"),
)
_ALLOWED_SETTINGS = set(SNAPSHOT_SETTINGS)

SNAPSHOT_APPOPS: tuple[str, ...] = (
    "SYSTEM_ALERT_WINDOW",
    "WRITE_SETTINGS",
    "REQUEST_INSTALL_PACKAGES",
    "GET_USAGE_STATS",
    "ACCESS_RESTRICTED_SETTINGS",
)
_ALLOWED_APPOPS = set(SNAPSHOT_APPOPS)
_ALLOWED_APPOP_MODES = frozenset({"allow", "deny", "ignore", "default", "foreground"})
VALID_SECTIONS = frozenset({"home", "apps_disabled", "settings", "appops", "sources"})

_HOME_COMPONENT_RE = re.compile(r"([A-Za-z][A-Za-z0-9_.]*/[A-Za-z0-9_.$]+)")
_APPOP_MODE_RE = re.compile(r"^\s*([A-Z0-9_]+)\s*:\s*([a-z]+)", re.IGNORECASE)


def _parse_home(raw: str) -> str | None:
    for line in reversed(raw.splitlines()):
        match = _HOME_COMPONENT_RE.search(line.strip())
        if match:
            return match.group(1)
    return None


def _parse_setting_value(raw: str) -> str | None:
    val = raw.strip()
    if not val or val.lower() == "null":
        return None
    return val


def diff_snapshot_data(
    saved: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    """Compare a saved snapshot payload against live state."""
    diff: dict[str, Any] = {}

    # 1. Default home activity
    saved_home = saved.get("home")
    curr_home = current.get("home")
    diff["home"] = {
        "changed": saved_home != curr_home,
        "saved": saved_home,
        "current": curr_home,
    }

    # 2. Third-party disabled packages
    saved_disabled = sorted(set(saved.get("apps_disabled") or []))
    curr_disabled = sorted(set(current.get("apps_disabled") or []))
    diff["apps_disabled"] = {
        "changed": saved_disabled != curr_disabled,
        "to_disable": sorted(set(saved_disabled) - set(curr_disabled)),
        "to_enable": sorted(set(curr_disabled) - set(saved_disabled)),
        "saved": saved_disabled,
        "current": curr_disabled,
    }

    # 3. Allowlisted settings
    saved_settings = saved.get("settings") or {}
    curr_settings = current.get("settings") or {}
    setting_changes = []
    for ns, key in SNAPSHOT_SETTINGS:
        full_key = f"{ns}:{key}"
        s_val = saved_settings.get(full_key)
        c_val = curr_settings.get(full_key)
        if s_val != c_val:
            setting_changes.append({"key": full_key, "saved": s_val, "current": c_val})
    diff["settings"] = {
        "changed": bool(setting_changes),
        "changes": setting_changes,
    }

    # 4. Key appops
    saved_ops = saved.get("appops") or {}
    curr_ops = current.get("appops") or {}
    appop_changes = []
    for pkg in sorted(set(saved_ops) | set(curr_ops)):
        s_map = saved_ops.get(pkg) or {}
        c_map = curr_ops.get(pkg) or {}
        for op in SNAPSHOT_APPOPS:
            if s_map.get(op) != c_map.get(op):
                appop_changes.append(
                    {"package": pkg, "op": op, "saved": s_map.get(op), "current": c_map.get(op)}
                )
    diff["appops"] = {
        "changed": bool(appop_changes),
        "changes": appop_changes,
    }

    # 5. Update subscriptions
    def _norm_src(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            [
                {
                    "package": item.get("package", ""),
                    "kind": item.get("kind", "github"),
                    "spec": item.get("spec", ""),
                    "asset_pattern": item.get("asset_pattern") or "",
                    "version_regex": item.get("version_regex") or "",
                    "include_prerelease": bool(item.get("include_prerelease")),
                    "auto_install": bool(item.get("auto_install")),
                    "enabled": bool(item.get("enabled", True)),
                }
                for item in (items or [])
            ],
            key=lambda x: (x["package"], x["kind"], x["spec"]),
        )

    saved_src = _norm_src(saved.get("sources") or [])
    curr_src = _norm_src(current.get("sources") or [])
    diff["sources"] = {
        "changed": saved_src != curr_src,
        "saved_count": len(saved_src),
        "current_count": len(curr_src),
    }

    return diff


class SnapshotManager:
    def __init__(
        self,
        settings: Settings,
        adb: AdbClient,
        probe: Probe,
        store: Store,
        deployer: Deployer,
    ) -> None:
        self._s = settings
        self._adb = adb
        self._probe = probe
        self._store = store
        self._deployer = deployer

    async def capture_live(self) -> dict[str, Any]:
        """Collect current TV configuration and tvagent subscriptions."""
        self._probe.require_online()
        script_lines = [
            "echo '@@HOME'",
            "cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN 2>/dev/null",
            "echo '@@APPS3'",
            "pm list packages -3 2>/dev/null",
            "echo '@@DISABLED3'",
            "pm list packages -3 -d 2>/dev/null",
        ]
        for idx, (ns, key) in enumerate(SNAPSHOT_SETTINGS):
            script_lines.append(f"echo '@@SET_{idx}'")
            script_lines.append(f"settings get {ns} {key} 2>/dev/null")
        script_lines.append("echo '@@END'")

        raw = await self._adb.shell("\n".join(script_lines), timeout=self._s.long_timeout)

        home = _parse_home(_section(raw, "HOME"))
        all_third = sorted(
            line.removeprefix("package:").strip()
            for line in _section(raw, "APPS3").splitlines()
            if line.startswith("package:")
        )
        disabled_third = sorted(
            line.removeprefix("package:").strip()
            for line in _section(raw, "DISABLED3").splitlines()
            if line.startswith("package:")
        )

        settings_map: dict[str, str | None] = {}
        for idx, (ns, key) in enumerate(SNAPSHOT_SETTINGS):
            settings_map[f"{ns}:{key}"] = _parse_setting_value(_section(raw, f"SET_{idx}"))

        sources_rows = await self._store.list_sources()
        sources = [
            {
                "package": row["package"],
                "kind": row["kind"],
                "spec": row["spec"],
                "asset_pattern": row["asset_pattern"] or "",
                "version_regex": row["version_regex"] or "",
                "include_prerelease": bool(row["include_prerelease"]),
                "auto_install": bool(row["auto_install"]),
                "enabled": bool(row["enabled"]),
            }
            for row in sources_rows
        ]

        # Collect appops for key third-party packages (default home, Aerial, subscribed apps).
        focus_pkgs: set[str] = set()
        if home and "/" in home:
            home_pkg = home.split("/", 1)[0]
            if home_pkg in all_third:
                focus_pkgs.add(home_pkg)
        if "app.orchard.tv" in all_third:
            focus_pkgs.add("app.orchard.tv")
        for src in sources:
            if src["package"] in all_third:
                focus_pkgs.add(src["package"])

        appops: dict[str, dict[str, str]] = {}
        for pkg in sorted(focus_pkgs):
            try:
                valid_package(pkg)
                out = await self._adb.shell(f"appops get {quote_arg(pkg)}", timeout=20)
            except Exception:  # noqa: BLE001 - best-effort per package
                continue
            ops_map: dict[str, str] = {}
            for line in out.splitlines():
                m = _APPOP_MODE_RE.match(line)
                if m and m.group(1).upper() in _ALLOWED_APPOPS:
                    mode = m.group(2).lower()
                    if mode in _ALLOWED_APPOP_MODES:
                        ops_map[m.group(1).upper()] = mode
            if ops_map:
                appops[pkg] = ops_map

        return {
            "home": home,
            "apps_third_party": all_third,
            "apps_disabled": disabled_third,
            "settings": settings_map,
            "appops": appops,
            "sources": sources,
        }

    async def create(self, name: str = "") -> dict[str, Any]:
        label = name.strip() or f"快照 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        data = await self.capture_live()
        snap_id = await self._store.add_snapshot(label, data)
        await self._store.add_event("snapshot.created", {"id": snap_id, "name": label})
        return {"id": snap_id, "name": label, "data": data}

    async def diff(self, snapshot_id: int) -> dict[str, Any]:
        snap = await self._store.get_snapshot(snapshot_id)
        if not snap:
            raise ValueError(f"snapshot {snapshot_id} not found")
        current = await self.capture_live()
        return {
            "id": snap["id"],
            "name": snap["name"],
            "created_at": snap["created_at"],
            "diff": diff_snapshot_data(snap["data"], current),
        }

    async def restore(self, snapshot_id: int, sections: list[str]) -> dict[str, Any]:
        snap = await self._store.get_snapshot(snapshot_id)
        if not snap:
            raise ValueError(f"snapshot {snapshot_id} not found")
        chosen = [s for s in sections if s in VALID_SECTIONS]
        if not chosen:
            raise ValueError(f"sections must include at least one of {sorted(VALID_SECTIONS)}")

        needs_device = bool(set(chosen) - {"sources"})
        if needs_device:
            self._probe.require_online()

        data = snap["data"]
        results: dict[str, list[dict[str, Any]]] = {}

        if "home" in chosen:
            step_res: list[dict[str, Any]] = []
            saved_home = data.get("home")
            if saved_home:
                res = await self._deployer.set_home(valid_component(saved_home))
                step_res.append(res)
            else:
                step_res.append({"ok": True, "skipped": "no home recorded"})
            results["home"] = step_res

        if "apps_disabled" in chosen:
            step_res = []
            raw = await self._adb.shell(
                "echo '@@ALL'; pm list packages -3; echo '@@DIS'; pm list packages -3 -d",
                timeout=30,
            )
            installed = {
                line.removeprefix("package:").strip()
                for line in _section(raw, "ALL").splitlines()
                if line.startswith("package:")
            }
            curr_dis = {
                line.removeprefix("package:").strip()
                for line in _section(raw, "DIS").splitlines()
                if line.startswith("package:")
            }
            target_dis = set(data.get("apps_disabled") or []) & installed
            for pkg in sorted(target_dis - curr_dis):
                valid_package(pkg)
                out = await self._adb.run(
                    ["shell", f"pm disable-user --user 0 {quote_arg(pkg)}"],
                    timeout=20,
                    check=False,
                )
                txt = out.decode("utf-8", "replace").strip()
                step_res.append({"package": pkg, "action": "disable", "ok": "Error" not in txt, "output": txt[:200]})
            for pkg in sorted(curr_dis - target_dis):
                valid_package(pkg)
                out = await self._adb.run(
                    ["shell", f"pm enable {quote_arg(pkg)}"],
                    timeout=20,
                    check=False,
                )
                txt = out.decode("utf-8", "replace").strip()
                step_res.append({"package": pkg, "action": "enable", "ok": "Error" not in txt, "output": txt[:200]})
            results["apps_disabled"] = step_res

        if "settings" in chosen:
            step_res = []
            saved_settings = data.get("settings") or {}
            for full_key, val in saved_settings.items():
                if ":" not in full_key:
                    continue
                ns, key = full_key.split(":", 1)
                if (ns, key) not in _ALLOWED_SETTINGS:
                    continue
                if val is None:
                    cmd = f"settings delete {ns} {key}"
                else:
                    cmd = f"settings put {ns} {key} {quote_arg(str(val))}"
                out = await self._adb.run(["shell", cmd], timeout=20, check=False)
                txt = out.decode("utf-8", "replace").strip()
                step_res.append({"key": full_key, "value": val, "ok": "Error" not in txt and "Exception" not in txt, "output": txt[:200]})
            results["settings"] = step_res

        if "appops" in chosen:
            step_res = []
            saved_ops = data.get("appops") or {}
            for pkg, ops_map in saved_ops.items():
                try:
                    pkg = valid_package(pkg)
                except ValueError:
                    continue
                for op, mode in (ops_map or {}).items():
                    op_u = str(op).upper()
                    mode_l = str(mode).lower()
                    if op_u not in _ALLOWED_APPOPS or mode_l not in _ALLOWED_APPOP_MODES:
                        continue
                    cmd = f"appops set {quote_arg(pkg)} {op_u} {mode_l}"
                    out = await self._adb.run(["shell", cmd], timeout=20, check=False)
                    txt = out.decode("utf-8", "replace").strip()
                    step_res.append({"package": pkg, "op": op_u, "mode": mode_l, "ok": "Error" not in txt and "Unknown operation" not in txt, "output": txt[:200]})
            results["appops"] = step_res

        if "sources" in chosen:
            step_res = []
            existing = {
                (row["package"], row["kind"], row["spec"]): row
                for row in await self._store.list_sources()
            }
            for item in data.get("sources") or []:
                try:
                    pkg = valid_package(str(item.get("package", "")))
                    kind = str(item.get("kind", "github"))
                    if kind not in ("github", "json", "url"):
                        continue
                    spec = str(item.get("spec", "")).strip()
                    if kind in ("json", "url"):
                        spec = validate_source_url(spec, allow_private=self._s.allow_private_sources)
                except ValueError as exc:
                    step_res.append({"package": item.get("package"), "ok": False, "output": str(exc)})
                    continue
                key = (pkg, kind, spec)
                if key in existing:
                    sid = existing[key]["id"]
                    await self._store.update_source(
                        sid,
                        {
                            "asset_pattern": str(item.get("asset_pattern") or ""),
                            "version_regex": str(item.get("version_regex") or ""),
                            "include_prerelease": int(bool(item.get("include_prerelease"))),
                            "auto_install": int(bool(item.get("auto_install"))),
                            "enabled": int(bool(item.get("enabled", True))),
                        },
                    )
                    step_res.append({"package": pkg, "action": "updated", "ok": True})
                else:
                    sid = await self._store.add_source(
                        package=pkg,
                        kind=kind,
                        spec=spec,
                        asset_pattern=str(item.get("asset_pattern") or ""),
                        version_regex=str(item.get("version_regex") or ""),
                        include_prerelease=bool(item.get("include_prerelease")),
                        auto_install=bool(item.get("auto_install")),
                    )
                    if not bool(item.get("enabled", True)):
                        await self._store.update_source(sid, {"enabled": 0})
                    step_res.append({"package": pkg, "action": "added", "ok": True})
            results["sources"] = step_res

        await self._store.add_event(
            "snapshot.restored", {"id": snap["id"], "name": snap["name"], "sections": chosen}
        )
        return {"id": snap["id"], "name": snap["name"], "sections": chosen, "results": results}
