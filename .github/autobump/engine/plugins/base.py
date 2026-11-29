"""Core Strategy Protocol, StrategyPlugin hooks, and BumpContext shared by all bump plugins."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import fnmatch
from pathlib import Path
import re
from typing import Any, Protocol

from ..common import (
    BumpError,
    BumpSkip,
    bump_ebuild_copyright_year,
    dist_manifest_line,
    list_release_ebuilds,
    parse_manifest,
    write_manifest,
)
from ..retention import apply_retention
from ..schema import AutomationConfig, PackageSpec


@dataclass(frozen=True)
class BumpContext:
    cfg: AutomationConfig
    spec: PackageSpec
    target_ver: str
    work: Path
    upload_vendor: bool = False

    @property
    def repo_root(self) -> Path:
        return self.cfg.repo_root

    @property
    def pkg_dir(self) -> Path:
        return self.cfg.repo_root / self.spec.pkg


class Strategy(Protocol):
    def __call__(self, ctx: BumpContext) -> str | None:
        """Apply bump for ctx; optionally return resolved final version string."""
        ...


LocalVersionFn = Callable[[Path, str], str | None]
CustomDetectFn = Callable[[AutomationConfig, PackageSpec], tuple[str, str] | None]
GuardAlertFn = Callable[[AutomationConfig, list[str]], tuple[list[dict[str, str]], list[dict[str, str]]]]
ValidateOptsFn = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class StrategyPlugin:
    """Declarative plugin descriptor inverting dependencies from core engine into plugins."""

    bump: Strategy
    local_version: LocalVersionFn | None = None
    detect_type: str = ""
    detect: CustomDetectFn | None = None
    guard_type: str = ""
    check_alerts: GuardAlertFn | None = None
    validate_opts: ValidateOptsFn | None = None


def require_latest_ebuild(ctx: BumpContext, *, skip_if_same: bool = True) -> tuple[str, Path]:
    """Return (latest_ver, latest_ebuild_path), raising BumpSkip if already at target_ver."""
    ebuilds = list_release_ebuilds(ctx.repo_root, ctx.spec.pkg)
    if not ebuilds:
        raise BumpError(f"No existing release ebuild found for {ctx.spec.pkg}")
    old_ver, old_eb = ebuilds[-1]
    if skip_if_same and re.sub(r"-r[0-9]+$", "", old_ver) == ctx.target_ver:
        raise BumpSkip(f"{ctx.spec.pkg} is already at {ctx.target_ver}")
    return old_ver, old_eb


def commit_ebuild_bump(
    ctx: BumpContext,
    *,
    new_ver: str,
    new_eb_text: str,
    downloaded: dict[str, Path],
    preserve_dists: tuple[str, ...] = (),
    dist_candidates_fn: Callable[[str], list[str]] | None = None,
) -> Path:
    """Write new ebuild, apply declarative retention policy, and regenerate thin Manifest."""
    pdir = ctx.pkg_dir
    new_eb = pdir / f"{ctx.spec.pn}-{new_ver}.ebuild"
    new_eb.write_text(bump_ebuild_copyright_year(new_eb_text), encoding="utf-8")

    manifest_path = pdir / "Manifest"
    entries: dict[str, str] = {}
    if ctx.spec.retention.type == "keep-latest":
        entries = parse_manifest(manifest_path)
    elif preserve_dists:
        for existing_name, existing_line in parse_manifest(manifest_path).items():
            if any(fnmatch.fnmatchcase(existing_name, pat) for pat in preserve_dists):
                entries[existing_name] = existing_line

    for distname, dl_path in downloaded.items():
        entries[distname] = dist_manifest_line(distname, dl_path)

    apply_retention(
        ctx.repo_root,
        ctx.spec.pkg,
        ctx.spec.retention,
        entries,
        dist_candidates_fn or (lambda _v: []),
    )
    write_manifest(manifest_path, entries)
    return new_eb
