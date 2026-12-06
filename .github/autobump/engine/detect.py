"""Overlay-agnostic update detection driven by metadata/autobump.toml."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .common import BumpError, get_local_version, run, version_key
from .notify import fetch_open_failure_issues, parse_issue_meta
from .plugins import run_custom_detect, run_guard_alerts
from .schema import AutomationConfig, generate_nvchecker_toml

_NV_LOG_ERR_RE = re.compile(r"^\[E\s+[^\]]+\]\s+([a-z0-9_-]+/[a-zA-Z0-9_+-]+):\s+(.+)$")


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


def detect_updates(
    cfg: AutomationConfig,
    *,
    only_pkg: str | None = None,
    throttle_failed: bool = False,
    skip_weekly: bool = False,
) -> dict[str, Any]:
    """Run nvchecker (generated from autobump.toml), plugin custom detectors, and guard alert checks."""
    updates: list[dict[str, Any]] = []
    throttled: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    zfs_alerts: list[dict[str, str]] = []

    def _cadence_active(pkg_spec: Any) -> bool:
        return bool(only_pkg) or not (skip_weekly and pkg_spec.cadence == "weekly")

    nv_pkgs = [
        pkg
        for pkg, spec in sorted(cfg.packages.items())
        if spec.detect.get("type") == "nvchecker"
        and (not only_pkg or pkg == only_pkg)
        and _cadence_active(spec)
    ]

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
        if not _cadence_active(spec):
            continue
        dtype = spec.detect.get("type", "none")
        if dtype not in ("none", "nvchecker"):
            try:
                found = run_custom_detect(cfg, spec)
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

    if throttle_failed and updates:
        open_issues = fetch_open_failure_issues(cfg)
        updates, throttled = filter_throttled_updates(updates, open_issues, cfg.notify.github_label)

    return {"updates": updates, "throttled": throttled, "errors": errors, "zfs_alerts": zfs_alerts}
