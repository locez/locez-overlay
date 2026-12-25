"""Shared ecosystem-agnostic vendor-tarball bump flow for Go, Rust, and Zig strategies."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Callable

from ..common import (
    BumpError,
    BumpSkip,
    bump_ebuild_copyright_year,
    dist_manifest_line,
    download_file,
    list_release_ebuilds,
    parse_manifest,
    write_manifest,
)
from ..deps import (
    DepsKind,
    deps_options_from_spec,
    deps_tarball_name,
    ensure_deps_tarball,
    rewrite_ebuild_deps_metadata,
)
from ..retention import apply_retention
from .base import BumpContext


def resolve_upstream_src(ctx: BumpContext) -> tuple[str, str]:
    """Resolve primary upstream source URL and distfile name from strategy options or GitHub tag."""
    spec = ctx.spec
    ver = ctx.target_ver
    url_tpl = str(spec.strategy_opts.get("url_template", ""))
    dist_tpl = str(spec.strategy_opts.get("dist_template", ""))
    if url_tpl and dist_tpl:
        return url_tpl.format(ver=ver), dist_tpl.format(ver=ver)
    upstream_repo = spec.detect.get("github")
    if not upstream_repo:
        raise BumpError(f"{spec.pkg}: strategy '{spec.strategy}' requires detect.github or strategy url/dist templates")
    prefix = spec.detect.get("prefix", "v")
    return (
        f"https://github.com/{upstream_repo}/archive/refs/tags/{prefix}{ver}.tar.gz",
        f"{spec.pn}-{ver}.tar.gz",
    )


def _extra_dist_specs(spec_opts: dict, pn: str, ver: str) -> list[tuple[str, str]]:
    """Expand optional strategy.extra_dists templates into (distname, url) pairs."""
    strip_prefix = str(spec_opts.get("tag_ver_strip_prefix", ""))
    tag_ver = ver[len(strip_prefix) :] if strip_prefix and ver.startswith(strip_prefix) else ver
    fmt = {"ver": ver, "tag_ver": tag_ver, "pn": pn}
    return [
        (str(extra["dist_template"]).format(**fmt), str(extra["url_template"]).format(**fmt))
        for extra in spec_opts.get("extra_dists", ())
    ]


def apply_vendor_retention(
    ctx: BumpContext,
    entries: dict[str, str],
    src_dist_for_ver: Callable[[str], str],
) -> None:
    """Prune superseded ebuilds and vendor distfile Manifest entries according to spec.retention."""
    spec = ctx.spec
    apply_retention(
        ctx.repo_root,
        spec.pkg,
        spec.retention,
        entries,
        lambda v: [
            src_dist_for_ver(v),
            deps_tarball_name(spec.pn, v),
            f"{spec.pn}-{v}-vendor.tar.xz",
            f"{spec.pn}-{v}-crates.tar.xz",
            *(distname for distname, _ in _extra_dist_specs(spec.strategy_opts, spec.pn, v)),
        ],
    )


def bump_vendor_package(ctx: BumpContext, *, kind: DepsKind) -> None:
    """Shared bump flow for Go (go-vendor), Rust (rust-vendor), and Zig (zig-vendor) packages."""
    pdir = ctx.pkg_dir
    spec = ctx.spec
    new_ver = ctx.target_ver
    overlay_repo = os.environ.get("GITHUB_REPOSITORY") or ctx.cfg.overlay.repository
    distfiles_repo = ctx.cfg.overlay.effective_distfiles_repo

    ebuilds = list_release_ebuilds(ctx.repo_root, spec.pkg)
    old_ver, old_eb = ebuilds[-1]
    if re.sub(r"-r[0-9]+$", "", old_ver) == new_ver:
        raise BumpSkip(f"{spec.pkg} already at {new_ver}")

    src_url, src_dist = resolve_upstream_src(ctx)
    deps_dist = deps_tarball_name(spec.pn, new_ver)
    src_dl = download_file(src_url, ctx.work / src_dist)
    deps_tar = ctx.work / deps_dist

    res = ensure_deps_tarball(
        pkg=spec.pkg,
        ver=new_ver,
        kind=kind,
        src_tar=src_dl,
        out_tar=deps_tar,
        distfiles_repo=distfiles_repo,
        overlay_repo=overlay_repo,
        upload=ctx.upload_vendor,
        options=deps_options_from_spec(spec, src_url=src_url),
    )

    eb_text = bump_ebuild_copyright_year(
        rewrite_ebuild_deps_metadata(
            old_eb.read_text(encoding="utf-8"),
            kind=kind,
            distfiles_repo=distfiles_repo,
            min_toolchain_ver=res.min_toolchain_ver,
        )
    )
    new_eb = pdir / f"{spec.pn}-{new_ver}.ebuild"
    new_eb.write_text(eb_text, encoding="utf-8")

    manifest_path = pdir / "Manifest"
    existing = parse_manifest(manifest_path)
    entries = dict(existing) if spec.retention.type == "keep-latest" else {}
    preserve_dists = tuple(str(p) for p in spec.strategy_opts.get("preserve_dists", ()))
    if preserve_dists:
        for distname, line in existing.items():
            if any(fnmatch.fnmatch(distname, pat) for pat in preserve_dists):
                entries[distname] = line
    entries[src_dist] = dist_manifest_line(src_dist, src_dl)
    entries[deps_dist] = dist_manifest_line(deps_dist, deps_tar)
    for extra_dist, extra_url in _extra_dist_specs(spec.strategy_opts, spec.pn, new_ver):
        extra_dl = download_file(extra_url, ctx.work / extra_dist)
        entries[extra_dist] = dist_manifest_line(extra_dist, extra_dl)
    dist_tpl = str(spec.strategy_opts.get("dist_template", ""))
    apply_vendor_retention(
        ctx,
        entries,
        lambda v: dist_tpl.format(ver=v) if dist_tpl else f"{spec.pn}-{v}.tar.gz",
    )
    write_manifest(manifest_path, entries)
