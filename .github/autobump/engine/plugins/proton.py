"""Multi-slot Proton strategies (proton-ge-bin, dwproton-bin)."""

from __future__ import annotations

import re

from ..common import BumpError, BumpSkip, download_file, list_release_ebuilds, run
from .base import BumpContext, commit_ebuild_bump

PROTON_GE_REPO = "GloriousEggroll/proton-ge-custom"
DWPROTON_HOST = "dawn.wine"
DWPROTON_REPO = "dawn-winery/dwproton"


def bump_proton_ge(ctx: BumpContext) -> None:
    ebuilds = list_release_ebuilds(ctx.repo_root, ctx.spec.pkg)
    if any(v == ctx.target_ver for v, _ in ebuilds):
        raise BumpSkip(f"{ctx.spec.pkg} already has {ctx.target_ver}")
    _, latest_eb = ebuilds[-1]

    repo = str(ctx.spec.detect.get("github") or PROTON_GE_REPO)
    prefix = str(ctx.spec.detect.get("prefix") or "GE-Proton")
    my_pv = ctx.target_ver.replace(".", "-")
    tag = f"{prefix}{my_pv}"
    distname = f"{tag}-x86_64.tar.gz"
    url = f"https://github.com/{repo}/releases/download/{tag}/{distname}"
    dl = download_file(url, ctx.work / distname)

    expected_vdf = f"{tag}-x86_64/compatibilitytool.vdf"
    res = run(["tar", "-xOf", str(dl), expected_vdf])
    if '"install_path" "."' not in res.stdout:
        raise BumpError(f"{distname}: unexpected compatibilitytool.vdf content")

    commit_ebuild_bump(
        ctx,
        new_ver=ctx.target_ver,
        new_eb_text=latest_eb.read_text(encoding="utf-8"),
        downloaded={distname: dl},
        dist_candidates_fn=lambda v: [
            f"{prefix}{v.replace('.', '-')}.tar.gz",
            f"{prefix}{v.replace('.', '-')}-x86_64.tar.gz",
        ],
    )


def bump_dwproton(ctx: BumpContext) -> None:
    ebuilds = list_release_ebuilds(ctx.repo_root, ctx.spec.pkg)
    if any(v == ctx.target_ver for v, _ in ebuilds):
        raise BumpSkip(f"{ctx.spec.pkg} already has {ctx.target_ver}")
    _, latest_eb = ebuilds[-1]
    eb_text = latest_eb.read_text(encoding="utf-8")

    host = str(ctx.spec.detect.get("host") or DWPROTON_HOST)
    repo = str(ctx.spec.detect.get("gitea") or DWPROTON_REPO)
    prefix = str(ctx.spec.detect.get("prefix") or "dwproton-")
    my_pv = ctx.target_ver.replace("_p", "-")
    tag = f"{prefix}{my_pv}"
    distname = f"{tag}-x86_64.tar.xz"
    url = f"https://{host}/{repo}/releases/download/{tag}/{distname}"
    dl = download_file(url, ctx.work / distname)

    listing_lines = set(run(["tar", "-tf", str(dl)]).stdout.splitlines())
    root_prefix = f"{tag}-x86_64/"
    if f"{root_prefix}compatibilitytool.vdf" not in listing_lines:
        raise BumpError(f"{distname} missing {root_prefix}compatibilitytool.vdf")

    expected_relpaths = re.findall(
        r"(files/lib/i386-linux-gnu/lib[^\s\\]+|protonfixes/files/bin/p(?:grep|kill))",
        eb_text,
    )
    missing = [p for p in expected_relpaths if f"{root_prefix}{p}" not in listing_lines]
    if missing:
        found_libs = sorted(
            line[len(root_prefix) :]
            for line in listing_lines
            if line.startswith(f"{root_prefix}files/lib/i386-linux-gnu/lib")
            and ("webp" in line or "sharpyuv" in line)
        )
        raise BumpError(
            f"{distname}: patchelf targets changed!\n"
            f"Missing: {missing}\n"
            f"Present webp/sharpyuv libs: {found_libs}"
        )

    commit_ebuild_bump(
        ctx,
        new_ver=ctx.target_ver,
        new_eb_text=eb_text,
        downloaded={distname: dl},
        dist_candidates_fn=lambda v: [f"{prefix}{v.replace('_p', '-')}-x86_64.tar.xz"],
    )
