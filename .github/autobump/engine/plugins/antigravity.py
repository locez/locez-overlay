"""Strategy for Google Antigravity CLI (multi-arch glibc + musl JSON manifests)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..common import BumpError, BumpSkip, download_file, http_get_text
from .base import BumpContext, commit_ebuild_bump, require_latest_ebuild

ANTIGRAVITY_CLI_MANIFEST_BASE = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
)

_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("linux_amd64", "amd64-glibc"),
    ("linux_amd64_musl", "amd64-musl"),
    ("linux_arm64", "arm64-glibc"),
    ("linux_arm64_musl", "arm64-musl"),
)


def _sha512_file(path: Path) -> str:
    h = hashlib.sha512()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest_base_from_detect(detect_url: str) -> str:
    cleaned = detect_url.strip().rstrip("/")
    if not cleaned:
        return ANTIGRAVITY_CLI_MANIFEST_BASE
    if cleaned.endswith(".json") and "/" in cleaned:
        return cleaned.rsplit("/", 1)[0]
    return cleaned


def bump_antigravity_cli(ctx: BumpContext) -> str:
    """Bump Antigravity CLI using its official Linux amd64/arm64 glibc+musl JSON manifests."""
    old_ver, old_eb = require_latest_ebuild(ctx)
    base_url = _manifest_base_from_detect(str(ctx.spec.detect.get("url") or ""))

    manifests: dict[str, dict[str, str]] = {}
    for platform, _ in _PLATFORMS:
        m_url = f"{base_url}/{platform}.json"
        data = json.loads(http_get_text(m_url))
        ver = str(data.get("version") or "").strip()
        url = str(data.get("url") or "").strip()
        sha512 = str(data.get("sha512") or "").strip().lower()
        if not ver or not url or not sha512:
            raise BumpError(f"Incomplete manifest fields from {m_url}")
        manifests[platform] = {"version": ver, "url": url, "sha512": sha512}

    new_ver = manifests["linux_amd64"]["version"]
    for platform, _ in _PLATFORMS[1:]:
        p_ver = manifests[platform]["version"]
        if p_ver != new_ver:
            raise BumpSkip(
                f"{ctx.spec.pkg} {platform} ({p_ver}) lags behind linux_amd64 ({new_ver}); waiting for sync"
            )

    if re.sub(r"-r[0-9]+$", "", old_ver) == new_ver:
        raise BumpSkip(f"{ctx.spec.pkg} already at {new_ver}")

    build_ids: dict[str, str] = {}
    build_pat = re.compile(rf"/{re.escape(new_ver)}-([0-9]+)/")
    for platform, _ in _PLATFORMS:
        m = build_pat.search(manifests[platform]["url"])
        if not m:
            raise BumpError(
                f"Could not extract build ID for {new_ver} from {platform} URL: {manifests[platform]['url']}"
            )
        build_ids[platform] = m.group(1)

    unique_ids = set(build_ids.values())
    if len(unique_ids) != 1:
        raise BumpError(f"Mismatched build IDs across platforms for {new_ver}: {build_ids}")
    build_id = next(iter(unique_ids))

    downloaded: dict[str, Path] = {}
    for platform, suffix in _PLATFORMS:
        distname = f"{ctx.spec.pn}-{new_ver}-{suffix}.tar.gz"
        dl = download_file(manifests[platform]["url"], ctx.work / distname)
        actual_sha512 = _sha512_file(dl)
        expected_sha512 = manifests[platform]["sha512"]
        if actual_sha512 != expected_sha512:
            raise BumpError(
                f"SHA512 mismatch for {distname}: expected {expected_sha512}, got {actual_sha512}"
            )
        downloaded[distname] = dl

    eb_text = old_eb.read_text(encoding="utf-8")
    eb_new = re.sub(r'^MY_BUILD_ID="[^"]+"', f'MY_BUILD_ID="{build_id}"', eb_text, count=1, flags=re.M)
    if f'MY_BUILD_ID="{build_id}"' not in eb_new:
        raise BumpError(f"Failed to update MY_BUILD_ID in {ctx.spec.pn} ebuild")

    commit_ebuild_bump(ctx, new_ver=new_ver, new_eb_text=eb_new, downloaded=downloaded)
    return new_ver
