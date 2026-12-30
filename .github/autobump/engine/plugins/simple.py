"""Generic single-slot strategies: pypi, github-release (template-driven), cider."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from ..common import BumpError, download_file, get_local_version, gh_api_json, http_get_text, run, version_key
from ..schema import AutomationConfig, PackageSpec
from .base import BumpContext, commit_ebuild_bump, require_latest_ebuild

CIDER_POOL_URL = "https://repo.cider.sh/apt/pool/main/"


def _replace_single_ebuild(
    ctx: BumpContext,
    dist_map: list[tuple[str, str]],
    *,
    verify_fn: Callable[[list[Path], Path], None] | None = None,
    preserve_dists: tuple[str, ...] = (),
    dist_candidates_fn: Callable[[str], list[str]] | None = None,
) -> None:
    _, old_eb = require_latest_ebuild(ctx)
    new_eb = ctx.pkg_dir / f"{ctx.spec.pn}-{ctx.target_ver}.ebuild"

    downloaded_map: dict[str, Path] = {}
    downloaded_list: list[Path] = []
    for distname, url in dist_map:
        dl = download_file(url, ctx.work / distname)
        downloaded_map[distname] = dl
        downloaded_list.append(dl)

    if verify_fn:
        verify_fn(downloaded_list, new_eb)

    commit_ebuild_bump(
        ctx,
        new_ver=ctx.target_ver,
        new_eb_text=old_eb.read_text(encoding="utf-8"),
        downloaded=downloaded_map,
        preserve_dists=preserve_dists,
        dist_candidates_fn=dist_candidates_fn,
    )


def bump_pypi(ctx: BumpContext) -> None:
    pypi_pkg = ctx.spec.detect.get("pypi") or ctx.spec.pn
    pypi_norm = pypi_pkg.replace("-", "_")
    meta = json.loads(http_get_text(f"https://pypi.org/pypi/{pypi_pkg}/{ctx.target_ver}/json"))
    info = meta.get("info") or {}
    if info.get("yanked"):
        reason = str(info.get("yanked_reason") or "yanked on PyPI").strip()
        raise BumpError(f"PyPI release {pypi_pkg}=={ctx.target_ver} is yanked: {reason}")
    sdist = next((u for u in meta.get("urls", []) if u.get("packagetype") == "sdist"), None)
    if not sdist:
        raise BumpError(f"No sdist found on PyPI for {pypi_pkg}=={ctx.target_ver}")
    if sdist.get("yanked"):
        reason = str(sdist.get("yanked_reason") or "yanked on PyPI").strip()
        raise BumpError(f"PyPI sdist for {pypi_pkg}=={ctx.target_ver} is yanked: {reason}")
    distname = sdist["filename"]
    if not distname.startswith((f"{pypi_pkg}-", f"{pypi_norm}-")):
        raise BumpError(f"Unexpected PyPI sdist filename: {distname}")
    _replace_single_ebuild(ctx, [(distname, sdist["url"])])


def detect_github_release_update(cfg: AutomationConfig, spec: PackageSpec) -> tuple[str, str] | None:
    """Detect the newest GitHub Release matching tag filters and required release assets."""
    local_ver = get_local_version(cfg.repo_root, spec.pkg, spec.strategy)
    if not local_ver:
        return None

    detect = spec.detect
    repo = str(detect.get("github", "")).strip()
    if not repo or "/" not in repo:
        raise BumpError(f"{spec.pkg}: github-release detect requires detect.github = 'owner/repo'")

    include_prereleases = bool(detect.get("include_prereleases", False))
    include_regex = str(detect.get("include_regex", "")).strip()
    prefix = str(detect.get("prefix", ""))
    from_pattern = str(detect.get("from_pattern", ""))
    to_pattern = str(detect.get("to_pattern", ""))
    required_assets = tuple(str(a) for a in detect.get("required_assets", ()))
    per_page = int(detect.get("per_page", 30))
    strip_prefix = str(spec.strategy_opts.get("tag_ver_strip_prefix", ""))

    releases = gh_api_json(f"repos/{repo}/releases?per_page={per_page}")
    if not isinstance(releases, list):
        raise BumpError(f"{spec.pkg}: unexpected GitHub releases payload for {repo}")

    candidates: list[str] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        if rel.get("prerelease") and not include_prereleases:
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        if include_regex and not re.search(include_regex, tag):
            continue
        if prefix:
            if not tag.startswith(prefix):
                continue
            ver = tag[len(prefix) :]
        else:
            ver = tag
        if from_pattern:
            ver = re.sub(from_pattern, to_pattern, ver)
        if not ver:
            continue

        if required_assets:
            asset_names = {
                str(a.get("name", ""))
                for a in (rel.get("assets") or ())
                if isinstance(a, dict)
            }
            tag_ver = ver[len(strip_prefix) :] if strip_prefix and ver.startswith(strip_prefix) else ver
            fmt = {"tag": tag, "ver": ver, "tag_ver": tag_ver, "pn": spec.pn}
            if any(tmpl.format(**fmt) not in asset_names for tmpl in required_assets):
                continue

        candidates.append(ver)

    if not candidates:
        raise BumpError(f"{spec.pkg}: no matching GitHub release with required assets found in {repo}")

    best_ver = max(candidates, key=version_key)
    if version_key(best_ver) > version_key(local_ver):
        return (local_ver, best_ver)
    return None


def bump_github_release(ctx: BumpContext) -> None:
    opts = ctx.spec.strategy_opts
    url_template = str(opts.get("url_template", ""))
    dist_template = str(opts.get("dist_template", ""))
    if not url_template or not dist_template:
        raise BumpError(
            f"{ctx.spec.pkg}: github-release strategy requires strategy.url_template and strategy.dist_template"
        )
    tag_ver = ctx.target_ver
    strip_prefix = str(opts.get("tag_ver_strip_prefix", ""))
    if strip_prefix and tag_ver.startswith(strip_prefix):
        tag_ver = tag_ver[len(strip_prefix) :]
    fmt = {"ver": ctx.target_ver, "tag_ver": tag_ver, "pn": ctx.spec.pn}
    dist_map: list[tuple[str, str]] = [
        (dist_template.format(**fmt), url_template.format(**fmt))
    ]
    for extra in opts.get("extra_dists", ()):
        dist_map.append((str(extra["dist_template"]).format(**fmt), str(extra["url_template"]).format(**fmt)))
    preserve_dists = tuple(str(p) for p in opts.get("preserve_dists", ()))
    _replace_single_ebuild(ctx, dist_map, preserve_dists=preserve_dists)


def bump_cider(ctx: BumpContext) -> None:
    pool_url = str(ctx.spec.detect.get("url") or CIDER_POOL_URL).rstrip("/")
    distname = f"cider-v{ctx.target_ver}-linux-x64.deb"
    url = f"{pool_url}/{distname}"

    def verify_cider(files: list[Path], _eb: Path) -> None:
        deb = files[0]
        ext = ctx.work / "cider_check"
        ext.mkdir(parents=True, exist_ok=True)
        run(["ar", "x", str(deb)], cwd=ext)
        data_tar = next(ext.glob("data.tar*"), None)
        if not data_tar:
            raise BumpError(f"{deb.name} missing data.tar*")
        listing = run(["tar", "-tf", str(data_tar)]).stdout
        for required in ("usr/lib/cider/Cider", "usr/share/applications/cider.desktop"):
            if required not in listing:
                raise BumpError(f"{deb.name} missing expected path: {required}")

    _replace_single_ebuild(ctx, [(distname, url)], verify_fn=verify_cider)
