"""Built-in strategy registry and unified bump_package() dispatcher."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..common import BumpError, BumpSkip, get_local_version, parse_manifest, register_local_version_hook
from ..schema import AutomationConfig, PackageSpec
from .antigravity import bump_antigravity_cli
from .base import BumpContext, CustomDetectFn, GuardAlertFn, Strategy, StrategyPlugin
from .cn_apps import bump_dingtalk, bump_feishu, bump_wps_office
from .go_vendor import bump_go_vendor
from .kernel import bump_cachyos, bump_xanmod, check_zfs_unlock_alerts, get_cachyos_local_version
from .proton import bump_dwproton, bump_proton_ge
from .rust import bump_rust_crates, bump_rust_vendor
from .simple import bump_cider, bump_github_release, bump_pypi, detect_github_release_update
from .tencent import bump_qqmusic, bump_tencent_qq, bump_wechat, detect_wechat_update
from .zig import bump_zig_vendor

__all__ = [
    "BumpContext",
    "PLUGINS",
    "STRATEGIES",
    "Strategy",
    "StrategyPlugin",
    "bump_package",
    "run_custom_detect",
    "run_guard_alerts",
    "strategy_supports_pinned_target",
]

PLUGINS: dict[str, StrategyPlugin] = {
    "pypi": StrategyPlugin(bump=bump_pypi, supports_pinned_target=True),
    "github-release": StrategyPlugin(
        bump=bump_github_release,
        detect_type="github-release",
        detect=detect_github_release_update,
        supports_pinned_target=True,
    ),
    "antigravity-cli": StrategyPlugin(bump=bump_antigravity_cli),
    "cider": StrategyPlugin(bump=bump_cider, supports_pinned_target=True),
    "proton-ge": StrategyPlugin(bump=bump_proton_ge, supports_pinned_target=True),
    "dwproton": StrategyPlugin(bump=bump_dwproton, supports_pinned_target=True),
    "tencent-qq": StrategyPlugin(bump=bump_tencent_qq),
    "qqmusic": StrategyPlugin(bump=bump_qqmusic),
    "wechat": StrategyPlugin(bump=bump_wechat, detect_type="wechat-head", detect=detect_wechat_update),
    "feishu": StrategyPlugin(bump=bump_feishu),
    "dingtalk": StrategyPlugin(bump=bump_dingtalk, supports_pinned_target=True),
    "wps-office": StrategyPlugin(bump=bump_wps_office),
    "go-vendor": StrategyPlugin(bump=bump_go_vendor, supports_pinned_target=True),
    "rust-vendor": StrategyPlugin(bump=bump_rust_vendor, supports_pinned_target=True),
    "rust-crates": StrategyPlugin(bump=bump_rust_crates, supports_pinned_target=True),
    "zig-vendor": StrategyPlugin(bump=bump_zig_vendor, supports_pinned_target=True),
    "kernel-xanmod": StrategyPlugin(
        bump=bump_xanmod,
        guard_type="keep-last-zfs-compatible",
        check_alerts=check_zfs_unlock_alerts,
        supports_pinned_target=True,
    ),
    "kernel-cachyos": StrategyPlugin(
        bump=bump_cachyos,
        local_version=get_cachyos_local_version,
        guard_type="keep-last-zfs-compatible",
        check_alerts=check_zfs_unlock_alerts,
        supports_pinned_target=True,
    ),
}

STRATEGIES: dict[str, Strategy] = {name: plugin.bump for name, plugin in PLUGINS.items()}

_CUSTOM_DETECTORS: dict[str, CustomDetectFn] = {}
_GUARD_ALERTS: dict[str, GuardAlertFn] = {}
for _name, _plugin in PLUGINS.items():
    if _plugin.local_version is not None:
        register_local_version_hook(_name, _plugin.local_version)
    if _plugin.detect_type and _plugin.detect is not None:
        _CUSTOM_DETECTORS[_plugin.detect_type] = _plugin.detect
    if _plugin.guard_type and _plugin.check_alerts is not None:
        _GUARD_ALERTS[_plugin.guard_type] = _plugin.check_alerts


def strategy_supports_pinned_target(strategy: str) -> bool:
    """Return True when the bump strategy fetches the exact requested target_ver rather than live latest."""
    plugin = PLUGINS.get(strategy)
    return bool(plugin and plugin.supports_pinned_target)


def run_custom_detect(cfg: AutomationConfig, spec: PackageSpec) -> tuple[str, str] | None:
    """Dispatch non-nvchecker detect.type to its registered plugin detector."""
    dtype = str(spec.detect.get("type", "none"))
    detector = _CUSTOM_DETECTORS.get(dtype)
    if detector is None:
        return None
    return detector(cfg, spec)


def run_guard_alerts(
    cfg: AutomationConfig,
    *,
    only_pkg: str | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Dispatch retention.guard alert checks to registered plugin alert hooks."""
    by_guard: dict[str, list[str]] = {}
    for pkg, spec in sorted(cfg.packages.items()):
        if only_pkg and pkg != only_pkg:
            continue
        guard = spec.retention.guard
        if guard and guard != "none" and guard in _GUARD_ALERTS:
            by_guard.setdefault(guard, []).append(pkg)

    alerts: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for guard, pkgs in by_guard.items():
        g_alerts, g_errors = _GUARD_ALERTS[guard](cfg, pkgs)
        alerts.extend(g_alerts)
        errors.extend(g_errors)
    return alerts, errors


def bump_package(
    cfg: AutomationConfig,
    pkg: str,
    target_ver: str,
    *,
    upload_vendor: bool = False,
    distdir: Path | None = None,
) -> dict[str, Any]:
    spec = cfg.get_package(pkg)
    local_ver = get_local_version(cfg.repo_root, pkg, spec.strategy) or "unknown"
    work = Path(tempfile.mkdtemp(prefix=f"autobump-{spec.slug}-"))
    try:
        strategy_fn = STRATEGIES.get(spec.strategy)
        if strategy_fn is None:
            raise BumpError(f"Unsupported or empty strategy '{spec.strategy}' for {pkg}")

        ctx = BumpContext(
            cfg=cfg,
            spec=spec,
            target_ver=target_ver,
            work=work,
            upload_vendor=upload_vendor,
        )
        resolved_ver = strategy_fn(ctx) or target_ver
        if distdir is not None:
            distdir.mkdir(parents=True, exist_ok=True)
            manifest_dists = parse_manifest(ctx.pkg_dir / "Manifest")
            for distname in manifest_dists:
                src_file = work / distname
                if src_file.is_file():
                    shutil.move(str(src_file), str(distdir / distname))
        return {
            "pkg": pkg,
            "slug": spec.slug,
            "strategy": spec.strategy,
            "local_ver": local_ver,
            "target_ver": resolved_ver,
            "policy": spec.policy,
            "status": "bumped",
            "message": f"Bumped {pkg}: {local_ver} -> {resolved_ver}",
        }
    except BumpSkip as exc:
        return {
            "pkg": pkg,
            "slug": spec.slug,
            "strategy": spec.strategy,
            "local_ver": local_ver,
            "target_ver": target_ver,
            "policy": spec.policy,
            "status": "skipped",
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "pkg": pkg,
            "slug": spec.slug,
            "strategy": spec.strategy,
            "local_ver": local_ver,
            "target_ver": target_ver,
            "policy": spec.policy,
            "status": "failed",
            "message": str(exc),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
