"""Overlay-agnostic update detection driven by metadata/autobump.toml."""

from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .common import BumpError, get_local_version, run, version_key
from .notify import fetch_open_failure_issues, parse_issue_meta
from .plugins import run_custom_detect, run_guard_alerts, strategy_supports_pinned_target
from .schema import AutomationConfig, PackageSpec, generate_nvchecker_toml

_NV_LOG_ERR_RE = re.compile(r"^\[E\s+[^\]]+\]\s+([a-z0-9_-]+/[a-zA-Z0-9_+-]+):\s+(.+)$")
_COOLDOWN_STATE_VERSION = 1
_MAX_SNAPSHOT_VERSIONS = 30


def _utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    dt = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _format_utc(dt: datetime.datetime) -> str:
    return _utc_now(dt).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return _utc_now(dt)


def _load_valid_cooldown_state(path: Path | None) -> dict[str, Any] | None:
    """Load and validate a persisted cooldown state file, returning None if missing or corrupt."""
    if path is None or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    raw_seen = raw.get("seen")
    if not isinstance(raw_seen, dict):
        return None
    cleaned: dict[str, dict[str, Any]] = {}
    for pkg, entry in raw_seen.items():
        if not isinstance(pkg, str) or not isinstance(entry, dict):
            continue
        raw_versions = entry.get("versions")
        if isinstance(raw_versions, dict):
            clean_vers: dict[str, str] = {}
            for ver, ts_raw in raw_versions.items():
                first_seen = _parse_utc(ts_raw)
                if isinstance(ver, str) and ver and first_seen is not None:
                    clean_vers[ver] = _format_utc(first_seen)
            if clean_vers:
                snap_entry: dict[str, Any] = {"versions": clean_vers}
                dtype = entry.get("detect_type")
                if isinstance(dtype, str) and dtype:
                    snap_entry["detect_type"] = dtype
                cleaned[pkg] = snap_entry
            continue
        ver = entry.get("version")
        first_seen = _parse_utc(entry.get("first_seen_at"))
        if isinstance(ver, str) and ver and first_seen is not None:
            cleaned[pkg] = {"version": ver, "first_seen_at": _format_utc(first_seen)}
    result: dict[str, Any] = {"version": _COOLDOWN_STATE_VERSION, "seen": cleaned}
    updated_at = _parse_utc(raw.get("updated_at"))
    if updated_at is not None:
        result["updated_at"] = _format_utc(updated_at)
    return result


def load_cooldown_state(path: Path | None, *, backup_path: Path | None = None) -> dict[str, Any]:
    """Load persisted cooldown first-seen state (fail-closed to empty state if missing/corrupt).

    When both `path` and `backup_path` are valid, prefers the more recently updated snapshot so
    an actions/cache LRU eviction or runner disk reset never silently zeroes out cooldown timers.
    """
    primary = _load_valid_cooldown_state(path)
    backup = _load_valid_cooldown_state(backup_path)
    if primary is None and backup is None:
        return {"version": _COOLDOWN_STATE_VERSION, "seen": {}}
    if primary is None:
        assert backup is not None
        return backup
    if backup is None:
        return primary
    p_ts = _parse_utc(primary.get("updated_at"))
    b_ts = _parse_utc(backup.get("updated_at"))
    if b_ts is not None and (p_ts is None or b_ts > p_ts):
        return backup
    if p_ts is None and b_ts is None and not primary["seen"] and backup["seen"]:
        return backup
    return primary


def save_cooldown_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": _COOLDOWN_STATE_VERSION,
        "seen": {k: state.get("seen", {})[k] for k in sorted(state.get("seen", {}))},
    }
    updated_at = _parse_utc(state.get("updated_at"))
    if updated_at is not None:
        payload["updated_at"] = _format_utc(updated_at)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _extract_snapshot_versions(entry: dict[str, Any] | None, now_dt: datetime.datetime) -> dict[str, datetime.datetime]:
    out: dict[str, datetime.datetime] = {}
    if not isinstance(entry, dict):
        return out
    raw_versions = entry.get("versions")
    if isinstance(raw_versions, dict):
        for ver, ts_raw in raw_versions.items():
            dt = _parse_utc(ts_raw)
            if isinstance(ver, str) and ver and dt is not None and dt <= now_dt:
                out[ver] = dt
    else:
        ver = entry.get("version")
        dt = _parse_utc(entry.get("first_seen_at"))
        if isinstance(ver, str) and ver and dt is not None and dt <= now_dt:
            out[ver] = dt
    return out


def _snapshot_detect_type_matches(entry: dict[str, Any] | None, spec: PackageSpec) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("versions"), dict):
        return True
    saved_dtype = entry.get("detect_type")
    prev_dtype = saved_dtype if isinstance(saved_dtype, str) and saved_dtype else "nvchecker"
    return prev_dtype == str(spec.detect.get("type", "none"))


def _is_mature_in_state(
    cfg: AutomationConfig,
    pkg: str,
    state: dict[str, Any],
    now_dt: datetime.datetime,
) -> bool:
    entry = state.get("seen", {}).get(pkg)
    if not isinstance(entry, dict):
        return False
    spec = cfg.get_package(pkg)
    if not _snapshot_detect_type_matches(entry, spec):
        return False
    min_age = cfg.effective_min_age_days(pkg)
    local_ver = get_local_version(cfg.repo_root, pkg, spec.strategy)
    raw_versions = entry.get("versions")
    if isinstance(raw_versions, dict):
        for ver, ts in raw_versions.items():
            dt = _parse_utc(ts)
            if dt is None:
                continue
            if local_ver and version_key(ver) <= version_key(local_ver):
                continue
            if (now_dt - dt).total_seconds() >= min_age * 86400:
                return True
        return False
    ver = entry.get("version")
    if local_ver and isinstance(ver, str) and ver and version_key(ver) <= version_key(local_ver):
        return False
    first_seen_dt = _parse_utc(entry.get("first_seen_at"))
    if first_seen_dt is None:
        return False
    return (now_dt - first_seen_dt).total_seconds() >= min_age * 86400


def apply_cooldown_filter(
    cfg: AutomationConfig,
    updates: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    checked_pkgs: set[str],
    errored_pkgs: set[str],
    woken_weekly_pkgs: set[str] | None = None,
    now: datetime.datetime | None = None,
    ignore_cooldown: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Enforce zero-fetch cooldown using persisted first-seen timestamps.

    - `cooldown_mode = "latest"` (default): tracks only the latest upstream version; if upstream
      advances before `min_age_days`, the timer resets so superseded/yanked versions are skipped.
    - `cooldown_mode = "snapshot"` (pinned-target strategies only): retains multiple observed
      candidate versions and releases the highest version that has aged >= `min_age_days`.
    """
    now_dt = _utc_now(now)
    now_str = _format_utc(now_dt)
    woken = woken_weekly_pkgs or set()
    seen: dict[str, dict[str, Any]] = {
        pkg: dict(entry)
        for pkg, entry in state.get("seen", {}).items()
        if pkg in cfg.packages and isinstance(entry, dict)
    }

    update_pkgs = {item["pkg"] for item in updates}
    for pkg in checked_pkgs:
        if pkg not in errored_pkgs and pkg not in update_pkgs:
            seen.pop(pkg, None)

    ready: list[dict[str, Any]] = []
    cooling_down: list[dict[str, Any]] = []

    for item in updates:
        pkg = item["pkg"]
        spec = cfg.get_package(pkg)
        local_ver = str(item["local_ver"])
        upstream_ver = str(item["upstream_ver"])
        min_age_days = cfg.effective_min_age_days(pkg)

        if ignore_cooldown or min_age_days <= 0:
            ready.append(item)
            continue

        if spec.cooldown_mode == "snapshot":
            if not strategy_supports_pinned_target(spec.strategy):
                raise BumpError(
                    f"{pkg}: cooldown_mode='snapshot' requires a pinned-target strategy, "
                    f"but strategy '{spec.strategy}' fetches live upstream latest"
                )
            cur_entry = seen.get(pkg) if _snapshot_detect_type_matches(seen.get(pkg), spec) else None
            versions = {
                ver: dt
                for ver, dt in _extract_snapshot_versions(cur_entry, now_dt).items()
                if version_key(ver) > version_key(local_ver)
            }
            has_immature = any((now_dt - dt).total_seconds() < min_age_days * 86400 for dt in versions.values())
            # When a weekly-cadence package wakes up mid-week solely to release a matured snapshot,
            # avoid adding a brand-new mid-week snapshot if this week's pending snapshot is already queued.
            if upstream_ver not in versions and not (pkg in woken and has_immature):
                versions[upstream_ver] = now_dt
            if len(versions) > _MAX_SNAPSHOT_VERSIONS:
                keep = sorted(versions, key=version_key, reverse=True)[:_MAX_SNAPSHOT_VERSIONS]
                versions = {v: versions[v] for v in keep}

            seen[pkg] = {
                "detect_type": str(spec.detect.get("type", "none")),
                "versions": {
                    v: _format_utc(versions[v]) for v in sorted(versions, key=version_key)
                },
            }
            mature = [
                ver for ver, dt in versions.items() if (now_dt - dt).total_seconds() >= min_age_days * 86400
            ]
            if mature:
                best_ver = max(mature, key=version_key)
                ready.append({**item, "upstream_ver": best_ver})
            else:
                # Report the soonest-to-mature candidate (earliest first_seen_at, tie-broken by highest version)
                soonest_dt = min(versions.values())
                soonest_ver = max((v for v, dt in versions.items() if dt == soonest_dt), key=version_key)
                elapsed_seconds = (now_dt - soonest_dt).total_seconds()
                cooling_down.append(
                    {
                        **item,
                        "upstream_ver": soonest_ver,
                        "latest_ver": upstream_ver,
                        "min_age_days": min_age_days,
                        "first_seen_at": _format_utc(soonest_dt),
                        "age_days": round(max(0.0, elapsed_seconds) / 86400.0, 2),
                        "ready_at": _format_utc(soonest_dt + datetime.timedelta(days=min_age_days)),
                    }
                )
            continue

        prev = seen.get(pkg)
        prev_dt = _parse_utc(prev.get("first_seen_at")) if prev and prev.get("version") == upstream_ver else None
        if prev_dt is None or prev_dt > now_dt:
            first_seen_dt = now_dt
            first_seen_str = now_str
            seen[pkg] = {"version": upstream_ver, "first_seen_at": first_seen_str}
        else:
            first_seen_dt = prev_dt
            first_seen_str = _format_utc(first_seen_dt)
            seen[pkg] = {"version": upstream_ver, "first_seen_at": first_seen_str}

        elapsed_seconds = (now_dt - first_seen_dt).total_seconds()
        if elapsed_seconds >= min_age_days * 86400:
            ready.append(item)
        else:
            ready_at = _format_utc(first_seen_dt + datetime.timedelta(days=min_age_days))
            cooling_down.append(
                {
                    **item,
                    "min_age_days": min_age_days,
                    "first_seen_at": first_seen_str,
                    "age_days": round(max(0.0, elapsed_seconds) / 86400.0, 2),
                    "ready_at": ready_at,
                }
            )

    return ready, cooling_down, {"version": _COOLDOWN_STATE_VERSION, "updated_at": now_str, "seen": seen}


def _parse_nvchecker_errors(stderr: str, default_pkg: str = "nvchecker") -> list[dict[str, str]]:
    """Collapse multi-line nvchecker error tracebacks into one concise entry per failing package."""
    by_pkg: dict[str, str] = {}
    fallback: list[str] = []
    for raw_line in (stderr or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _NV_LOG_ERR_RE.match(line)
        if m:
            pkg, msg = m.group(1), m.group(2).strip()
            # Prefer concise `no-result` summary when present; otherwise keep first error for that pkg.
            if pkg not in by_pkg or msg.startswith("no-result"):
                by_pkg[pkg] = msg[:400]
            continue
        if ("failed" in line.lower() or "error" in line.lower()) and not line.startswith("nvchecker."):
            if line[:400] not in fallback:
                fallback.append(line[:400])

    if by_pkg:
        return [{"pkg": pkg, "error": msg} for pkg, msg in sorted(by_pkg.items())]
    return [{"pkg": default_pkg, "error": msg} for msg in fallback]


def filter_throttled_updates(
    updates: list[dict[str, Any]],
    open_issues: Sequence[str | dict[str, str]],
    label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Skip updates whose exact (pkg, upstream_ver) already has an open failure issue.

    Accepts either structured issue dicts (`{"title": ..., "body": ...}`) or legacy title strings.
    """
    failed_pairs: set[tuple[str, str]] = set()
    for issue in open_issues:
        if isinstance(issue, str):
            meta = parse_issue_meta("", title=issue, label=label)
        else:
            meta = parse_issue_meta(
                issue.get("body", ""),
                title=issue.get("title", ""),
                label=label,
            )
        pkg = meta.get("pkg", "")
        target_ver = meta.get("target_ver", "")
        if pkg and target_ver:
            failed_pairs.add((pkg, target_ver))

    kept: list[dict[str, Any]] = []
    throttled: list[dict[str, Any]] = []
    for item in updates:
        if (item["pkg"], item["upstream_ver"]) in failed_pairs:
            throttled.append({**item, "reason": "open failure issue already exists for this version"})
        else:
            kept.append(item)
    return kept, throttled


def filter_dependency_updates(
    cfg: AutomationConfig,
    updates: list[dict[str, Any]],
    cooldown_state: dict[str, Any] | None = None,
    *,
    now: datetime.datetime | None = None,
    ignore_cooldown: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Defer co-versioned updates until every package in `spec.depends_on` reaches the target version on master."""
    now_dt = _utc_now(now)
    kept: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    for item in updates:
        pkg = item["pkg"]
        spec = cfg.get_package(pkg)
        if not spec.depends_on:
            kept.append(item)
            continue

        local_ver = str(item["local_ver"])
        target_ver = str(item["upstream_ver"])
        dep_locals: list[tuple[str, str | None]] = [
            (dep, get_local_version(cfg.repo_root, dep, cfg.get_package(dep).strategy))
            for dep in spec.depends_on
        ]
        missing = [dep for dep, ver in dep_locals if not ver]
        if missing:
            deferred.append({**item, "reason": f"waiting for {', '.join(missing)} (no local version)"})
            continue

        resolved_deps = [(dep, str(ver)) for dep, ver in dep_locals]
        blocking = [(dep, ver) for dep, ver in resolved_deps if version_key(ver) < version_key(target_ver)]
        if not blocking:
            kept.append(item)
            continue

        cap_ver = min((ver for _, ver in resolved_deps), key=version_key)
        min_age_days = cfg.effective_min_age_days(pkg)
        can_catch_up = False
        if version_key(cap_ver) > version_key(local_ver):
            if ignore_cooldown or min_age_days <= 0 or cooldown_state is None:
                can_catch_up = True
            elif spec.cooldown_mode == "snapshot":
                raw_dep_entry = cooldown_state.get("seen", {}).get(pkg)
                dep_entry = raw_dep_entry if _snapshot_detect_type_matches(raw_dep_entry, spec) else None
                snap_versions = _extract_snapshot_versions(dep_entry, now_dt)
                cap_dt = snap_versions.get(cap_ver)
                if cap_dt is not None and (now_dt - cap_dt).total_seconds() >= min_age_days * 86400:
                    can_catch_up = True

        if can_catch_up:
            kept.append({**item, "upstream_ver": cap_ver})
        else:
            block_desc = ", ".join(f"{dep} (local {ver})" for dep, ver in blocking)
            deferred.append({**item, "reason": f"waiting for {block_desc} >= {target_ver}"})

    return kept, deferred


def detect_updates(
    cfg: AutomationConfig,
    *,
    only_pkg: str | None = None,
    throttle_failed: bool = False,
    skip_weekly: bool = False,
    cooldown_state_file: Path | None = None,
    cooldown_backup_file: Path | None = None,
    ignore_cooldown: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Run nvchecker (generated from autobump.toml), plugin custom detectors, cooldown gate, and guard alert checks."""
    updates: list[dict[str, Any]] = []
    cooling_down: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    throttled: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    zfs_alerts: list[dict[str, str]] = []
    now_dt = _utc_now(now)
    cooldown_state = (
        load_cooldown_state(cooldown_state_file, backup_path=cooldown_backup_file)
        if cooldown_state_file is not None
        else None
    )

    woken_weekly_pkgs: set[str] = set()

    def _cadence_active(pkg: str, pkg_spec: Any) -> bool:
        if only_pkg or not (skip_weekly and pkg_spec.cadence == "weekly"):
            return True
        # Wake weekly-cadence packages once their persisted cooldown entry has matured so cron jitter
        # never pushes a 7-day cooldown to 14 days.
        if cooldown_state is not None and _is_mature_in_state(cfg, pkg, cooldown_state, now_dt):
            woken_weekly_pkgs.add(pkg)
            return True
        return False

    nv_pkgs = [
        pkg
        for pkg, spec in sorted(cfg.packages.items())
        if spec.detect.get("type") == "nvchecker"
        and (not only_pkg or pkg == only_pkg)
        and _cadence_active(pkg, spec)
    ]
    resolved_pkgs: set[str] = set()

    if nv_pkgs:
        with tempfile.TemporaryDirectory(prefix="nvchecker-") as tmp:
            tdir = Path(tmp)
            conf_path = generate_nvchecker_toml(
                cfg, tdir / "nvchecker.toml", tdir / "old.json", tdir / "new.json", only_pkgs=set(nv_pkgs)
            )
            (tdir / "old.json").write_text('{"version": 2, "data": {}}\n', encoding="utf-8")
            nv_cmd = ["nvchecker", "-c", str(conf_path)]
            if only_pkg:
                nv_cmd.extend(["-e", only_pkg])
            nv_env = dict(os.environ)
            gh_tok = nv_env.get("NVCHECKER_GITHUB_TOKEN") or nv_env.get("GITHUB_TOKEN") or nv_env.get("GH_TOKEN")
            if gh_tok:
                # Native nvchecker reads GitHub tokens from a keyfile ([keys] github = "..."),
                # NOT from NVCHECKER_GITHUB_TOKEN env var (which left calls unauthenticated at 60 req/hr).
                escaped_tok = gh_tok.replace("\\", "\\\\").replace('"', '\\"')
                keyfile = tdir / "keyfile.toml"
                keyfile.write_text(f'[keys]\ngithub = "{escaped_tok}"\n', encoding="utf-8")
                keyfile.chmod(0o600)
                nv_cmd.extend(["-k", str(keyfile)])
            res = run(nv_cmd, env=nv_env, check=False)
            new_file = tdir / "new.json"
            if not new_file.exists():
                raise BumpError(f"nvchecker failed to produce output:\n{res.stderr or res.stdout}")
            data = json.loads(new_file.read_text(encoding="utf-8")).get("data", {})

            errors.extend(_parse_nvchecker_errors(res.stderr or "", only_pkg or "nvchecker"))

            for pkg in nv_pkgs:
                spec = cfg.packages[pkg]
                upstream_ver = data.get(pkg, {}).get("version")
                local_ver = get_local_version(cfg.repo_root, pkg, spec.strategy)
                if not upstream_ver or not local_ver:
                    continue
                resolved_pkgs.add(pkg)
                if version_key(upstream_ver) > version_key(local_ver):
                    updates.append(
                        {
                            "pkg": pkg,
                            "slug": spec.slug,
                            "strategy": spec.strategy,
                            "local_ver": local_ver,
                            "upstream_ver": upstream_ver,
                            "policy": spec.policy,
                        }
                    )

    for pkg, spec in sorted(cfg.packages.items()):
        if only_pkg and pkg != only_pkg:
            continue
        if not _cadence_active(pkg, spec):
            continue
        dtype = spec.detect.get("type", "none")
        if dtype not in ("none", "nvchecker"):
            try:
                found = run_custom_detect(cfg, spec)
                resolved_pkgs.add(pkg)
                if found:
                    local_ver, probe_tag = found
                    updates.append(
                        {
                            "pkg": pkg,
                            "slug": spec.slug,
                            "strategy": spec.strategy,
                            "local_ver": local_ver,
                            "upstream_ver": probe_tag,
                            "policy": spec.policy,
                        }
                    )
            except Exception as exc:
                errors.append({"pkg": pkg, "error": str(exc)})

    guard_alerts, guard_errors = run_guard_alerts(cfg, only_pkg=only_pkg)
    zfs_alerts.extend(guard_alerts)
    errors.extend(guard_errors)

    if cooldown_state_file is not None:
        assert cooldown_state is not None
        errored_pkgs = {e["pkg"] for e in errors if e.get("pkg") in cfg.packages}
        updates, cooling_down, next_state = apply_cooldown_filter(
            cfg,
            updates,
            cooldown_state,
            checked_pkgs=resolved_pkgs,
            errored_pkgs=errored_pkgs,
            woken_weekly_pkgs=woken_weekly_pkgs,
            now=now_dt,
            ignore_cooldown=ignore_cooldown,
        )
        save_cooldown_state(cooldown_state_file, next_state)
        if cooldown_backup_file is not None:
            try:
                save_cooldown_state(cooldown_backup_file, next_state)
            except OSError:
                pass
        cooldown_state = next_state

    if updates:
        updates, deferred = filter_dependency_updates(
            cfg,
            updates,
            cooldown_state,
            now=now_dt,
            ignore_cooldown=ignore_cooldown,
        )

    if throttle_failed and updates:
        open_issues = fetch_open_failure_issues(cfg)
        updates, throttled = filter_throttled_updates(updates, open_issues, cfg.notify.github_label)

    return {
        "updates": updates,
        "cooling_down": cooling_down,
        "deferred": deferred,
        "throttled": throttled,
        "errors": errors,
        "zfs_alerts": zfs_alerts,
    }
