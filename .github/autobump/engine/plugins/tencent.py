"""Strategies for Tencent Linux desktop packages (tencent-qq, wechat, qqmusic)."""

from __future__ import annotations

import json
import re
import urllib.request

from ..common import (
    BumpError,
    BumpSkip,
    USER_AGENT,
    download_file,
    extract_deb_control_field,
    get_local_version,
    http_get_text,
    http_head,
    parse_manifest,
    version_key,
)
from ..schema import AutomationConfig, PackageSpec
from .base import BumpContext, commit_ebuild_bump, require_latest_ebuild

WECHAT_X64_URL = "https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb"
WECHAT_ARM64_URL = "https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_arm64.deb"
QQ_CONFIG_URL = "https://cdn-go.cn/qq-web/im.qq.com_new/latest/rainbow/linuxConfig.js"
QQ_SIGN_API_URL = "https://im.qq.com/http2rpc/gotrpc/noauth/trpc.qqntv2.urlsign.UrlSign/GetSign"
QQMUSIC_DOWNLOAD_PAGE = "https://y.qq.com/download/download.html"


def sign_tencent_qq_url(url: str, *, timeout: int = 30) -> str:
    """Sign a qqdl.gtimg.cn URL directly via Tencent's official UrlSign RPC."""
    req = urllib.request.Request(
        QQ_SIGN_API_URL,
        data=json.dumps({"url": url}).encode("utf-8"),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "X-Oidb": json.dumps({"uint32_command": "0x9b8e", "uint32_service_type": 1}),
            "Origin": "https://im.qq.com",
            "Referer": "https://im.qq.com/",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    signed = (payload.get("data") or {}).get("url")
    if not isinstance(signed, str) or not signed.startswith("https://qqdl.gtimg.cn/"):
        raise BumpError(f"Unexpected Tencent QQ UrlSign response for {url}: {payload!r}")
    return signed


def bump_tencent_qq(ctx: BumpContext) -> str:
    _, old_eb = require_latest_ebuild(ctx)
    config_url = str(ctx.spec.detect.get("url") or QQ_CONFIG_URL)

    js = http_get_text(config_url)
    m = re.search(r"var\s+params\s*=\s*(\{.*?\});", js, re.S)
    if not m:
        raise BumpError("Failed to parse params JSON from Tencent QQ linuxConfig.js")
    params = json.loads(m.group(1))
    amd64_url = params["x64DownloadUrl"]["deb"]
    arm64_url = params["armDownloadUrl"]["deb"]

    url_m = re.match(r"^(https://[^/]+/.+?)/QQ_([0-9.]+_[0-9]+)_amd64_01\.deb$", amd64_url)
    if not url_m:
        raise BumpError(f"Unexpected Tencent QQ amd64 URL format: {amd64_url}")
    base_url = url_m.group(1)
    new_ver = re.sub(r"_([0-9]+)$", r"_p\1", url_m.group(2))

    amd64_dist = f"{ctx.spec.pn}-{new_ver}_amd64.deb"
    arm64_dist = f"{ctx.spec.pn}-{new_ver}_arm64.deb"
    amd64_dl = download_file(sign_tencent_qq_url(amd64_url), ctx.work / amd64_dist)
    arm64_dl = download_file(sign_tencent_qq_url(arm64_url), ctx.work / arm64_dist)

    deb_ver = extract_deb_control_field(amd64_dl, "Version", ctx.work)
    build_m = re.search(r"-([0-9]+)$", deb_ver)
    if not build_m:
        raise BumpError(f"Cannot extract BUILD number from QQ deb Version '{deb_ver}'")
    new_build = build_m.group(1)

    eb_text = old_eb.read_text(encoding="utf-8")
    eb_text_new = re.sub(r'^BUILD="[^"]+"', f'BUILD="{new_build}"', eb_text, count=1, flags=re.M)
    eb_text_new = re.sub(
        r'printf "https://[^"]+/QQ_\$\{PV/p/\}_\$\{2:-\$1\}_01\.deb"',
        f'printf "{base_url}/QQ_${{PV/p/}}_${{2:-$1}}_01.deb"',
        eb_text_new,
        count=1,
    )
    if f'BUILD="{new_build}"' not in eb_text_new or base_url not in eb_text_new:
        raise BumpError("Failed to update BUILD or qq_src_uri() in tencent-qq ebuild")

    commit_ebuild_bump(
        ctx,
        new_ver=new_ver,
        new_eb_text=eb_text_new,
        downloaded={amd64_dist: amd64_dl, arm64_dist: arm64_dl},
    )
    return new_ver


def detect_wechat_update(cfg: AutomationConfig, spec: PackageSpec) -> tuple[str, str] | None:
    pdir = cfg.repo_root / spec.pkg
    local_ver = get_local_version(cfg.repo_root, spec.pkg, spec.strategy)
    if not local_ver:
        return None
    manifest = parse_manifest(pdir / "Manifest")
    cur_dist = f"{spec.pn}-{local_ver}_x86_64.deb"
    cur_size = None
    if cur_dist in manifest:
        parts = manifest[cur_dist].split()
        if len(parts) >= 3 and parts[2].isdigit():
            cur_size = int(parts[2])
    hdrs = http_head(WECHAT_X64_URL)
    cl = hdrs.get("content-length", "")
    if not cl.isdigit():
        raise BumpError(f"WeChat HEAD response for {WECHAT_X64_URL} missing valid Content-Length header")
    remote_size = int(cl)
    if cur_size is not None and remote_size != cur_size:
        return (local_ver, f"size-{remote_size}")
    return None


def bump_wechat(ctx: BumpContext) -> str:
    old_ver, old_eb = require_latest_ebuild(ctx, skip_if_same=False)
    old_base = re.sub(r"-r[0-9]+$", "", old_ver)

    x64_tmp = download_file(WECHAT_X64_URL, ctx.work / "WeChatLinux_x86_64.deb")
    new_ver = extract_deb_control_field(x64_tmp, "Version", ctx.work)
    if new_ver == old_base:
        raise BumpError(
            f"WeChat upstream silent repack detected: Version is still {new_ver} "
            f"but Content-Length changed to {x64_tmp.stat().st_size} bytes. Manual check required."
        )
    if version_key(new_ver) <= version_key(old_base):
        raise BumpError(f"WeChat upstream version {new_ver} is not newer than local {old_base}")

    arm64_tmp = download_file(WECHAT_ARM64_URL, ctx.work / "WeChatLinux_arm64.deb")
    arm_ver = extract_deb_control_field(arm64_tmp, "Version", ctx.work)
    if arm_ver != new_ver:
        raise BumpError(f"WeChat arch version mismatch: x86_64={new_ver}, arm64={arm_ver}")

    commit_ebuild_bump(
        ctx,
        new_ver=new_ver,
        new_eb_text=old_eb.read_text(encoding="utf-8"),
        downloaded={
            f"{ctx.spec.pn}-{new_ver}_x86_64.deb": x64_tmp,
            f"{ctx.spec.pn}-{new_ver}_arm64.deb": arm64_tmp,
        },
    )
    return new_ver


def bump_qqmusic(ctx: BumpContext) -> str:
    """Bump media-sound/qqmusic using the official static signed URL on y.qq.com/download/download.html."""
    old_ver, old_eb = require_latest_ebuild(ctx)
    download_page = str(ctx.spec.detect.get("url") or QQMUSIC_DOWNLOAD_PAGE)

    html = http_get_text(download_page)
    m = re.search(
        r"(https://c\.y\.qq\.com/cgi-bin/file_redirect\.fcg\?bid=dldir&file="
        r"ecosfile_plink%2Fmusic_clntupate%2Flinux%2Fother%2Fqqmusic_([0-9]+(?:\.[0-9]+)+)_amd64\.deb"
        r"&sign=([A-Za-z0-9_-]+))",
        html,
    )
    if not m:
        raise BumpError("Failed to parse official QQ Music Linux amd64 signed URL from y.qq.com")
    dl_url, new_ver, new_sign = m.group(1), m.group(2), m.group(3)
    if re.sub(r"-r[0-9]+$", "", old_ver) == new_ver:
        raise BumpSkip(f"{ctx.spec.pkg} already at {new_ver}")

    distname = f"{ctx.spec.pn}-{new_ver}_amd64.deb"
    dl = download_file(dl_url, ctx.work / distname)

    eb_text = old_eb.read_text(encoding="utf-8")
    eb_new = re.sub(r'^MY_SIGN="[^"]+"', f'MY_SIGN="{new_sign}"', eb_text, count=1, flags=re.M)
    if f'MY_SIGN="{new_sign}"' not in eb_new:
        raise BumpError("Failed to update MY_SIGN in qqmusic ebuild")

    commit_ebuild_bump(ctx, new_ver=new_ver, new_eb_text=eb_new, downloaded={distname: dl})
    return new_ver
