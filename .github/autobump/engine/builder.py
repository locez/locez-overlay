"""Gentoo stage3 + official binhost build & integration smoke-test runner."""

from __future__ import annotations

import re
import shlex
from typing import Any

from .common import list_release_ebuilds
from .schema import AutomationConfig, PackageSpec

HEAVY_MEM_PACKAGES: tuple[str, ...] = (
    "net-libs/webkit-gtk",
    "dev-qt/qtwebengine",
    "llvm-core/llvm",
    "llvm-core/clang",
    "sys-devel/gcc",
    "dev-lang/rust",
    "dev-lang/zig",
)


def resolve_target_atom(cfg: AutomationConfig, pkg: str, *, live: bool = False) -> str:
    if live:
        return f"={pkg}-9999"
    ebuilds = list_release_ebuilds(cfg.repo_root, pkg)
    if ebuilds:
        return f"={pkg}-{ebuilds[-1][0]}"
    pn = pkg.split("/", 1)[1]
    if (cfg.repo_root / pkg / f"{pn}-9999.ebuild").exists():
        return f"={pkg}-9999"
    return pkg


def describe_build_params(
    cfg: AutomationConfig,
    pkg: str,
    *,
    live: bool = False,
    python_target: str = "",
) -> dict[str, Any]:
    """Return the exact Portage build & smoke-test parameters used by CI for a package."""
    spec = cfg.packages.get(pkg)
    if spec is None:
        return {}
    atom = resolve_target_atom(cfg, pkg, live=live)
    mode = spec.build.mode
    use_sets = [list(s) for s in spec.build.effective_use_sets()]
    use_list = list(use_sets[0])
    if mode == "emerge-full" and spec.build.test and "test" not in use_list:
        use_list.append("test")
    if python_target and f"python_targets_{python_target}" not in use_list:
        use_list.append(f"python_targets_{python_target}")
    binpkg_opts = (
        f"--usepkg --getbinpkg --usepkg-exclude={pkg} --binpkg-changed-deps=y"
        if cfg.build.use_binhost
        else ""
    )
    emerge_cmd = (
        f"emerge --pretend --verbose {atom}"
        if mode == "dep-resolve"
        else f"emerge --verbose --oneshot {binpkg_opts} --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-continue=y {atom}".replace("  ", " ")
    )
    return {
        "atom": atom,
        "build_mode": mode,
        "use": use_list,
        "use_sets": use_sets,
        "test": bool(mode == "emerge-full" and spec.build.test),
        "check_kconfig": bool(spec.build.check_kconfig),
        "live": bool(live or atom.endswith("-9999")),
        "python_target": python_target,
        "extra_pkgs": list(spec.build.extra_pkgs),
        "smoke_test_script": spec.smoke_test_script,
        "emerge_cmd": emerge_cmd,
    }


def _render_target_portage_setup(
    spec: PackageSpec,
    *,
    atom: str,
    emerge_common_opts: str,
    python_target: str = "",
) -> list[str]:
    """Render target package USE / FEATURES=test / PYTHON_TARGETS setup shared by build-test & cold repair."""
    pkg = spec.pkg
    mode = spec.build.mode
    lines: list[str] = []
    if mode in ("emerge-full", "emerge-bin"):
        target_use = list(spec.build.use)
        if mode == "emerge-full" and spec.build.test:
            # Enable USE=test in package.use so Portage installs test? ( ... ) BDEPENDs
            # (e.g. pytest / pyqt6[testlib]); package.env FEATURES=test alone runs src_test
            # after dep-calc without pulling test dependencies.
            if "test" not in target_use:
                target_use.append("test")
            lines.append(f"echo {shlex.quote(pkg + ' run-tests.conf')} > /etc/portage/package.env/target")
        if python_target:
            target_use.append(f"python_targets_{python_target}")
        if target_use:
            lines.append(
                f"echo {shlex.quote(pkg + ' ' + ' '.join(target_use))} > /etc/portage/package.use/10-target"
            )
        if python_target:
            lines += [
                "mkdir -p /etc/portage/profile",
                f"echo {shlex.quote(f'-python_targets_{python_target}')} >> /etc/portage/profile/use.stable.mask",
                'echo "dev-lang/python ~${GENTOO_ARCH}" >> /etc/portage/package.accept_keywords/overlay',
                "# Prefer single-target mode for dev-python/* + target pkg so heavy deps (pyqt6/cython/lxml)",
                "# compile once instead of twice; additively enable target globally so non-dev-python/*",
                "# Python bindings (e.g. app-arch/brotli[python]) also expose it without breaking stage3 tools.",
                "cat > /etc/portage/package.use/00-python-target <<'PYTARGET'",
                f"*/* PYTHON_TARGETS: {python_target}",
                f"dev-python/* PYTHON_TARGETS: -* {python_target}",
                f"{pkg} PYTHON_TARGETS: -* {python_target}",
                "PYTARGET",
                f"if emerge {emerge_common_opts} --pretend --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-continue=y {shlex.quote(atom)} >/dev/null 2>&1; then",
                f"  echo 'Using single-target PYTHON_TARGETS={python_target} for dev-python/* and {pkg}'",
                "else",
                f"  echo 'Single-target {python_target} probe failed; falling back to additive PYTHON_TARGETS'",
                "  rm -f /etc/portage/package.use/zz-autounmask",
                "  cat > /etc/portage/package.use/00-python-target <<'PYTARGET'",
                f"*/* PYTHON_TARGETS: {python_target}",
                f"{pkg} PYTHON_TARGETS: -* {python_target}",
                "PYTARGET",
                "fi",
            ]
    elif mode == "kernel-sources":
        first_flags = " ".join(spec.build.effective_use_sets()[0])
        if first_flags:
            lines.append(f"echo {shlex.quote(pkg + ' ' + first_flags)} > /etc/portage/package.use/target")
    return lines


def _render_smoke_block(
    spec: PackageSpec,
    overlay_mount: str,
    emerge_common_opts: str,
    *,
    atom: str = "",
    python_target: str = "",
) -> list[str]:
    if not spec.smoke_test_script:
        return []
    block: list[str] = [f"echo '=== [smoke_test] {spec.pkg} ==='"]
    if spec.build.extra_pkgs:
        extra = " ".join(shlex.quote(p) for p in spec.build.extra_pkgs)
        block.append(f"emerge {emerge_common_opts} {extra}")
    block.append("(")
    # Exclude /usr/local/{bin,sbin} so pre-baked CI tools cannot shadow emerged /usr/bin binaries.
    block.extend(
        [
            '  _clean_path=""',
            '  IFS=":" read -ra _path_parts <<< "${PATH:-}"',
            '  for _p in "${_path_parts[@]}"; do',
            '    if [[ -z "${_p}" || "${_p%/}" == "/usr/local/bin" || "${_p%/}" == "/usr/local/sbin" ]]; then continue; fi',
            '    _clean_path="${_clean_path:+${_clean_path}:}${_p}"',
            "  done",
            '  export PATH="${_clean_path:-/usr/sbin:/usr/bin:/sbin:/bin}"',
            "  hash -r",
        ]
    )
    if atom:
        block.append(f"  export CI_PKG_ATOM={shlex.quote(atom)}")
        prefix = f"={spec.pkg}-"
        if atom.startswith(prefix):
            pkg_pv = re.sub(r"-r[0-9]+$", "", atom[len(prefix) :])
            if pkg_pv:
                block.append(f"  export CI_PKG_PV={shlex.quote(pkg_pv)}")
    if python_target and python_target.startswith("python"):
        # Point Gentoo python-exec (/usr/bin/python3) to the target interpreter being validated.
        py_exe = python_target.replace("_", ".")
        block.append(f"  export EPYTHON={shlex.quote(py_exe)}")
    for k, v in sorted(spec.build.env.items()):
        block.append(f"  export {k}={shlex.quote(v)}")
    script_path = f"{overlay_mount.rstrip('/')}/{spec.smoke_test_script.lstrip('/')}"
    block.append(f"  bash {shlex.quote(script_path)}")
    block.append(")")
    return block


def _render_portage_bootstrap(
    cfg: AutomationConfig,
    *,
    overlay_mount: str,
    log_dir: str,
    extra_dirs: tuple[str, ...] = (),
    make_conf_lines: tuple[str, ...] = (),
) -> list[str]:
    """Render shared Gentoo stage3 bootstrap (arch detection, tree, profile, overlay, binhost, make.conf)."""
    repo_name = cfg.overlay.name

    binhost_lines: list[str] = []
    if cfg.build.use_binhost:
        binhost_lines = [
            f"BINHOST_URI={shlex.quote(cfg.build.binhost_uri)}",
            'if [[ "${GENTOO_ARCH}" != "amd64" ]]; then',
            '  BINHOST_URI="${BINHOST_URI/\\/amd64\\/binpackages\\///${GENTOO_ARCH}/binpackages/}"',
            '  BINHOST_URI="${BINHOST_URI/\\/x86-64\\///${BINHOST_SUBARCH}/}"',
            "fi",
            "mkdir -p /etc/portage/binrepos.conf",
            "cat > /etc/portage/binrepos.conf/gentoobinhost.conf <<BINHOST",
            "[gentoobinhost]",
            "priority = 1",
            "sync-uri = ${BINHOST_URI}",
            "verify-signature = false",
            "BINHOST",
        ]

    profile_lines: list[str] = []
    if cfg.build.profile:
        profile_lines = [
            f"PROFILE={shlex.quote(cfg.build.profile)}",
            'PROFILE="${PROFILE/\\/amd64\\///${GENTOO_ARCH}/}"',
            'if [[ "$(readlink -f /etc/portage/make.profile 2>/dev/null || true)" != *"/profiles/${PROFILE}" ]]; then',
            '  eselect profile set "${PROFILE}"',
            "fi",
        ]

    base_dirs = (
        shlex.quote(log_dir),
        "/etc/portage/repos.conf",
        "/etc/portage/package.accept_keywords",
        "/etc/portage/package.use",
        *extra_dirs,
    )

    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'case "$(uname -m)" in',
        '  x86_64)  GENTOO_ARCH="amd64"; BINHOST_SUBARCH="x86-64" ;;',
        '  aarch64) GENTOO_ARCH="arm64"; BINHOST_SUBARCH="arm64" ;;',
        '  *)       GENTOO_ARCH="$(uname -m)"; BINHOST_SUBARCH="$(uname -m)" ;;',
        "esac",
        f"mkdir -p {' '.join(base_dirs)}",
        "",
        "# 1. Configure main gentoo tree, profile + mounted overlay",
        'if [[ ! -d /var/db/repos/gentoo/metadata ]] || [[ "${CI_FORCE_TREE_SYNC:-0}" == "1" ]]; then',
        "  emerge-webrsync -q || { sleep 5; emerge-webrsync -q; }",
        "fi",
        *profile_lines,
        "cat > /etc/portage/repos.conf/00-gentoo.conf <<'GENTOO'",
        "[DEFAULT]",
        "main-repo = gentoo",
        "",
        "[gentoo]",
        "location = /var/db/repos/gentoo",
        "auto-sync = no",
        "GENTOO",
        f"cat > /etc/portage/repos.conf/{repo_name}.conf <<'REPO'",
        f"[{repo_name}]",
        f"location = {overlay_mount}",
        "priority = 100",
        "auto-sync = no",
        "REPO",
        *binhost_lines,
        "",
        "# 2. Global CI Portage settings",
        "cat >> /etc/portage/make.conf <<'MAKECONF'",
        'ACCEPT_LICENSE="*"',
        'CONFIG_PROTECT="-*"',
        r'FETCHCOMMAND="wget -t 3 --connect-timeout=15 --read-timeout=30 --dns-timeout=15 --passive-ftp -O \"\${DISTDIR}/\${FILE}\" \"\${URI}\""',
        r'RESUMECOMMAND="wget -c -t 3 --connect-timeout=15 --read-timeout=30 --dns-timeout=15 --passive-ftp -O \"\${DISTDIR}/\${FILE}\" \"\${URI}\""',
        'PORTAGE_FETCH_CHECKSUM_TRY_MIRRORS="3"',
        *make_conf_lines,
        "MAKECONF",
        f'echo "*/*::{repo_name} ~${{GENTOO_ARCH}}" > /etc/portage/package.accept_keywords/overlay',
    ]
    return lines


def _render_concurrency_and_cache_setup(*, enable_compiler_caches: bool = True) -> list[str]:
    """Render concurrency limits, heavy-memory package throttle, and optional ccache/sccache/go-cache setup."""
    lines: list[str] = [
        "# Seed pre-fetched distfiles inside container (avoids host UID/portage ownership conflicts)",
        "if [[ -d /seed-distfiles ]]; then",
        "  cp -af /seed-distfiles/. /var/cache/distfiles/",
        "fi",
        "# Ensure top-level distfiles entries are readable by portage without recursive walk over git3-src",
        "chown portage:portage /var/cache/distfiles /var/cache/distfiles/git3-src",
        "find /var/cache/distfiles -maxdepth 1 -type f ! -user portage -exec chown portage:portage {} + 2>/dev/null || true",
        'NPROC="${CI_MAKE_JOBS:-$(nproc)}"',
        'LOAD_AVG="${CI_LOAD_AVERAGE:-${NPROC}}"',
        "MEM_KB=\"$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || echo 0)\"",
        '[[ "${MEM_KB}" =~ ^[0-9]+$ ]] || MEM_KB=0',
        "if [[ -r /sys/fs/cgroup/memory.max ]]; then",
        '  CG_MEM="$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo max)"',
        '  if [[ "${CG_MEM}" =~ ^[0-9]+$ ]] && (( CG_MEM > 0 && (MEM_KB == 0 || CG_MEM / 1024 < MEM_KB) )); then',
        '    MEM_KB="$(( CG_MEM / 1024 ))"',
        "  fi",
        "fi",
        'MEM_GIB="$(( MEM_KB / 1048576 ))"',
        'if [[ -n "${CI_EMERGE_JOBS:-}" ]]; then',
        '  EMERGE_JOBS="${CI_EMERGE_JOBS}"',
        "elif (( MEM_GIB > 0 && MEM_GIB <= 24 )); then",
        '  EMERGE_JOBS="1"',
        "else",
        '  EMERGE_JOBS="2"',
        "fi",
        'echo "MAKEOPTS=\\"-j${NPROC} -l${LOAD_AVG}\\"" >> /etc/portage/make.conf',
        "",
        "# Throttle memory-heavy C++/toolchain builds on all architectures using explicit cap or container RAM",
        'if [[ "${CI_HEAVY_MAKE_JOBS:-}" =~ ^[0-9]+$ ]] && (( CI_HEAVY_MAKE_JOBS > 0 )); then',
        '  HEAVY_JOBS="${CI_HEAVY_MAKE_JOBS}"',
        "elif (( MEM_GIB > 0 )); then",
        '  HEAVY_JOBS="$(( MEM_GIB / 5 ))"',
        "  if (( HEAVY_JOBS < 1 )); then HEAVY_JOBS=1; fi",
        "else",
        '  HEAVY_JOBS="2"',
        "fi",
        'if [[ "${NPROC}" =~ ^[0-9]+$ ]] && (( HEAVY_JOBS > NPROC )); then',
        '  HEAVY_JOBS="${NPROC}"',
        "fi",
        "cat > /etc/portage/env/heavy-mem.conf <<HEAVYCONF",
        'MAKEOPTS="-j${HEAVY_JOBS} -l${HEAVY_JOBS}"',
        'NINJAOPTS="-j${HEAVY_JOBS} -l${HEAVY_JOBS}"',
        'CMAKE_BUILD_PARALLEL_LEVEL="${HEAVY_JOBS}"',
        'CARGO_BUILD_JOBS="${HEAVY_JOBS}"',
        'CFLAGS="\\${CFLAGS} -O1 -g0"',
        'CXXFLAGS="\\${CXXFLAGS} -O1 -g0"',
        "HEAVYCONF",
        "cat > /etc/portage/package.env/00-heavy-mem <<'HEAVYMEM'",
        *[f"{atom} heavy-mem.conf" for atom in HEAVY_MEM_PACKAGES],
        "HEAVYMEM",
        "",
        "# Refresh local CI binpkg index if restored from cache or stale index exists",
        "if [[ -f /var/cache/binpkgs/Packages ]] || find /var/cache/binpkgs -name '*.gpkg.tar' -print -quit 2>/dev/null | grep -q .; then",
        "  emaint binhost --fix >/dev/null 2>&1 || true",
        "fi",
    ]
    if enable_compiler_caches:
        lines += [
            "",
            "# Optional persistent compiler caches (mounted on self-hosted X64 runners)",
            'if [[ "${CI_ENABLE_CCACHE:-0}" == "1" ]] && [[ -d /var/cache/ccache ]]; then',
            "  if ! command -v ccache >/dev/null 2>&1; then",
            '    emerge --quiet --oneshot --noreplace --usepkg --getbinpkg --usepkgonly --jobs="${EMERGE_JOBS}" --load-average="${LOAD_AVG}" dev-util/ccache || true',
            "  fi",
            "  if command -v ccache >/dev/null 2>&1; then",
            "    chmod a+rwx /var/cache/ccache 2>/dev/null || true",
            "    cat > /var/cache/ccache/ccache.conf <<CCACHECONF",
            'max_size = ${CI_CCACHE_MAXSIZE:-50G}',
            "compression = true",
            "compression_level = 6",
            "base_dir = /var/tmp/portage",
            "hash_dir = false",
            "sloppiness = locale,time_macros",
            "umask = 000",
            "CCACHECONF",
            "    cat >> /etc/portage/make.conf <<'CCACHEMAKE'",
            'FEATURES="${FEATURES} ccache"',
            'CCACHE_DIR="/var/cache/ccache"',
            "CCACHEMAKE",
            "  fi",
            "fi",
            'if [[ "${CI_ENABLE_SCCACHE:-0}" == "1" ]] && [[ -s /usr/local/bin/sccache ]] && [[ -x /usr/local/bin/sccache ]] && [[ -d /var/cache/sccache ]]; then',
            "  chown portage:portage /var/cache/sccache 2>/dev/null || true",
            "  find /var/cache/sccache ! -user portage -exec chown portage:portage {} + 2>/dev/null || true",
            '  if su -s /bin/bash portage -c "HOME=/var/tmp/portage SCCACHE_DIR=/var/cache/sccache SCCACHE_CACHE_SIZE=\\"${CI_SCCACHE_CACHE_SIZE:-30G}\\" SCCACHE_IDLE_TIMEOUT=0 /usr/local/bin/sccache --start-server" >/dev/null 2>&1; then',
            "    # Guard RUSTC_WRAPPER via bashrc (-s check + portage UID check) so committed hot-scene",
            "    # repair images and RESTRICT=userpriv builds fall back cleanly to rustc.",
            "    cat >> /etc/portage/bashrc <<'SCCACHEBASHRC'",
            'if [[ "${EBUILD_PHASE:-}" == "compile" || "${EBUILD_PHASE:-}" == "test" ]]; then',
            '  if [[ "$(id -un)" == "portage" ]] && [[ -s /usr/local/bin/sccache && -x /usr/local/bin/sccache && -d /var/cache/sccache ]]; then',
            '    export RUSTC_WRAPPER="/usr/local/bin/sccache"',
            '    export SCCACHE_DIR="/var/cache/sccache"',
            "  fi",
            "fi",
            "SCCACHEBASHRC",
            "  fi",
            "fi",
            'if [[ "${CI_ENABLE_GOCACHE:-0}" == "1" ]] && [[ -d /var/cache/go-build ]]; then',
            "  chown portage:portage /var/cache/go-build 2>/dev/null || true",
            "  chmod a+rwx /var/cache/go-build 2>/dev/null || true",
            "  find /var/cache/go-build ! -user portage -exec chown portage:portage {} + 2>/dev/null || true",
            "  cat >> /etc/portage/bashrc <<'GOBASHRC'",
            'if [[ "${EBUILD_PHASE:-}" == "compile" || "${EBUILD_PHASE:-}" == "test" ]]; then',
            '  [[ -d /var/cache/go-build ]] && export GOCACHE="/var/cache/go-build"',
            "fi",
            "GOBASHRC",
            "fi",
        ]
    return lines


def render_container_test_script(
    cfg: AutomationConfig,
    spec: PackageSpec,
    *,
    atom: str,
    overlay_mount: str = "/overlay",
    log_dir: str = "/build-logs",
    python_target: str = "",
    verify_only: bool = False,
) -> str:
    """Generate a self-contained bash script to run inside Gentoo stage3 (or verify_only inside repair)."""
    mode = spec.build.mode
    pkg = spec.pkg
    use_sets = spec.build.effective_use_sets()

    # Note: omit explicit --binpkg-respect-use=y (already default for --usepkg/--getbinpkg);
    # passing it explicitly causes Portage to disable --autounmask-use.
    emerge_common_opts = (
        '--verbose --quiet-build=y --oneshot --jobs="${EMERGE_JOBS}" --load-average="${LOAD_AVG}"'
        f" --usepkg --usepkg-exclude={shlex.quote(pkg)}"
        + ("" if verify_only else f" --buildpkg-exclude={shlex.quote(pkg)}")
        + " --binpkg-changed-deps=y"
    )
    if cfg.build.use_binhost:
        emerge_common_opts += " --getbinpkg"

    if verify_only:
        lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            'case "$(uname -m)" in',
            '  x86_64)  GENTOO_ARCH="amd64" ;;',
            '  aarch64) GENTOO_ARCH="arm64" ;;',
            '  *)       GENTOO_ARCH="$(uname -m)" ;;',
            "esac",
            'NPROC="${CI_MAKE_JOBS:-$(nproc)}"',
            'LOAD_AVG="${CI_LOAD_AVERAGE:-${NPROC}}"',
            'EMERGE_JOBS="${CI_EMERGE_JOBS:-1}"',
            # Repair containers mount /var/cache/binpkgs read-only; disable buildpkg incrementally
            # (Portage keeps FEATURES="test" from package.env because FEATURES is incremental).
            'export FEATURES="-buildpkg"',
            f"mkdir -p {shlex.quote(log_dir)} /etc/portage/package.use /etc/portage/package.env /etc/portage/env",
            "echo 'FEATURES=\"test\"' > /etc/portage/env/run-tests.conf",
        ]
    else:
        lines = _render_portage_bootstrap(
            cfg,
            overlay_mount=overlay_mount,
            log_dir=log_dir,
            extra_dirs=(
                "/var/cache/binpkgs",
                "/var/cache/distfiles/git3-src",
                "/etc/portage/env",
                "/etc/portage/package.env",
            ),
            make_conf_lines=(
                'FEATURES="${FEATURES} -sandbox -usersandbox -ipc-sandbox -network-sandbox -pid-sandbox -userfetch -merge-sync -binpkg-request-signature binpkg-ignore-signature -gpg-keepalive -parallel-fetch buildpkg binpkg-multi-instance parallel-install qa-unresolved-soname-deps"',
                f"PORTAGE_LOGDIR={shlex.quote(log_dir)}",
            ),
        )
        lines += _render_concurrency_and_cache_setup(enable_compiler_caches=(mode != "dep-resolve"))
        lines += [
            "",
            "# Accept ** for live ebuilds being tested",
            f"echo '{pkg} **' >> /etc/portage/package.accept_keywords/overlay",
            "echo 'FEATURES=\"test\"' > /etc/portage/env/run-tests.conf",
            "",
            "# Capture build.log, emerge-fetch.log, patch *.rej hunks (+ context), and ps tree on failure/timeout",
            "capture_diag_logs() {",
            "  for f in /var/tmp/portage/*/*/temp/build.log; do",
            f'    [[ -f "$f" ]] && cp -a "$f" {shlex.quote(log_dir)}/build.log || true',
            "  done",
            f'  [[ -f /var/log/emerge-fetch.log ]] && cp -a /var/log/emerge-fetch.log {shlex.quote(log_dir)}/emerge-fetch.log || true',
            f"  python3 - {shlex.quote(log_dir)} <<'REJEOF' 2>/dev/null || true",
            "import pathlib, re, sys",
            "log_dir = pathlib.Path(sys.argv[1])",
            "rejs = sorted(pathlib.Path('/var/tmp/portage').rglob('*.rej'))[:10]",
            "if not rejs:",
            "    sys.exit(0)",
            "out = []",
            "for rej in rejs:",
            "    txt = rej.read_text(encoding='utf-8', errors='replace').strip()",
            "    blk = f'=== REJECT: {rej} ===\\n{txt[:3000]}'",
            "    tgt = rej.with_suffix('')",
            "    if tgt.is_file():",
            "        m = re.search(r'^@@\\s+-([0-9]+)', txt, re.M)",
            "        if m:",
            "            c = max(1, int(m.group(1)))",
            "            ls = tgt.read_text(encoding='utf-8', errors='replace').splitlines()",
            "            lo, hi = max(0, c - 35), min(len(ls), c + 45)",
            "            snip = '\\n'.join(f'{i+1:5d}: {ls[i]}' for i in range(lo, hi))",
            "            blk += f'\\n--- Target: {tgt} (lines {lo+1}-{hi}) ---\\n{snip[:3000]}'",
            "    out.append(blk)",
            "(log_dir / 'patch-rejects.log').write_text('\\n\\n'.join(out) + '\\n', encoding='utf-8')",
            "REJEOF",
            "}",
            "trap 'capture_diag_logs' ERR",
            f"trap 'ps auxf > {shlex.quote(log_dir)}/timeout-ps.log 2>&1 || true; capture_diag_logs; exit 143' TERM INT",
        ]

    if mode == "dep-resolve":
        lines += [
            f"echo '=== [dep-resolve] {atom} ==='",
            f"emerge --pretend --verbose {shlex.quote(atom)}",
        ]
    elif mode in ("emerge-full", "emerge-bin"):
        lines += _render_target_portage_setup(
            spec,
            atom=atom,
            emerge_common_opts=emerge_common_opts,
            python_target=python_target,
        )
        lines += [
            f"echo '=== [{mode}] Installing dependencies & building {atom} ==='",
            f"emerge {emerge_common_opts} --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-continue=y {shlex.quote(atom)}",
        ]
        lines += _render_smoke_block(spec, overlay_mount, emerge_common_opts, atom=atom, python_target=python_target)
    elif mode == "kernel-sources":
        for idx, flags in enumerate(use_sets, 1):
            flag_str = " ".join(flags)
            lines += [
                f"echo '=== [kernel-sources set #{idx}] {atom} USE=\"{flag_str}\" ==='",
                f"echo {shlex.quote(pkg + ' ' + flag_str)} > /etc/portage/package.use/target",
                f"emerge {emerge_common_opts} --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-continue=y {shlex.quote(atom)}",
            ]
            lines += _render_smoke_block(spec, overlay_mount, emerge_common_opts, atom=atom)
            if spec.build.check_kconfig:
                lines += [
                    "KDIR=$(ls -dt /usr/src/linux-* | head -n1)",
                    'echo "Running Kconfig defconfig check in ${KDIR}..."',
                    'make -C "${KDIR}" O=/tmp/kconfig-check defconfig >/dev/null',
                    "rm -rf /tmp/kconfig-check",
                ]

    if mode != "dep-resolve":
        lines += [
            'if [[ "${CI_ENABLE_CCACHE:-0}" == "1" ]] && command -v ccache >/dev/null 2>&1; then',
            "  echo '=== [ccache stats] ==='",
            '  CCACHE_DIR="/var/cache/ccache" ccache -s || true',
            "fi",
            'if [[ "${CI_ENABLE_SCCACHE:-0}" == "1" ]] && [[ -s /usr/local/bin/sccache ]] && [[ -x /usr/local/bin/sccache ]]; then',
            "  echo '=== [sccache stats] ==='",
            "  su -s /bin/bash portage -c 'HOME=/var/tmp/portage SCCACHE_DIR=/var/cache/sccache /usr/local/bin/sccache --show-stats' || true",
            "fi",
        ]
    lines.append(f"echo 'BUILD_TEST_PASSED: {atom}'")
    return "\n".join(lines) + "\n"


def render_health_check_script(
    cfg: AutomationConfig,
    *,
    overlay_mount: str = "/overlay",
    log_dir: str = "/health-logs",
) -> str:
    """Generate a single-container script that sweeps dep-resolve for all packages & probes signer/upstream URLs."""
    repo_name = cfg.overlay.name
    emerge_binpkg_opts = "--usepkg --getbinpkg --binpkg-changed-deps=y" if cfg.build.use_binhost else ""

    lines = _render_portage_bootstrap(
        cfg,
        overlay_mount=overlay_mount,
        log_dir=log_dir,
        make_conf_lines=('FEATURES="${FEATURES} -binpkg-request-signature binpkg-ignore-signature -gpg-keepalive"',),
    )
    lines += [
        "FAILURES=()",
        f"HEALTH_FAIL_TSV={shlex.quote(f'{log_dir}/health-failures.tsv')}",
        ': > "${HEALTH_FAIL_TSV}"',
        "",
        "echo '=== [1/2] Full-overlay dependency resolution sweep ==='",
    ]

    for pkg, spec in sorted(cfg.packages.items()):
        atom = resolve_target_atom(cfg, pkg)
        if atom.endswith("-9999"):
            lines.append(f"echo {shlex.quote(pkg + ' **')} >> /etc/portage/package.accept_keywords/overlay")
        use_flags = list(spec.build.effective_use_sets()[0])
        if spec.build.mode == "emerge-full" and spec.build.test and "test" not in use_flags:
            use_flags.append("test")
        lines.append(
            "rm -f /etc/portage/package.use/10-target /etc/portage/package.use/zz-autounmask /etc/portage/package.accept_keywords/zz-autounmask"
        )
        if use_flags:
            lines.append(
                f"echo {shlex.quote(pkg + ' ' + ' '.join(use_flags))} > /etc/portage/package.use/10-target"
            )
        safe_slug = shlex.quote(f"{log_dir}/dep-{spec.slug}.log")
        pkg_opts = f"{emerge_binpkg_opts} --usepkg-exclude={shlex.quote(pkg)}".strip()
        lines += [
            f"echo '--- [dep-resolve] {atom} ---'",
            f"emerge {pkg_opts} --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-only=y {shlex.quote(atom)} >/dev/null 2>&1 || true",
            f"if emerge --pretend --verbose {pkg_opts} {shlex.quote(atom)} >{safe_slug} 2>&1; then",
            f"  echo '  OK: {atom}'",
            "else",
            f"  echo '  FAILED: {atom}'",
            f"  tail -n 30 {safe_slug} || true",
            f"  FAILURES+=({shlex.quote('dep-resolve: ' + atom)})",
            f"  printf 'dep-resolve\\t%s\\t%s\\t%s\\n' {shlex.quote(pkg)} {shlex.quote(atom)} {shlex.quote(f'dep-{spec.slug}.log')} >> \"${{HEALTH_FAIL_TSV}}\"",
            "fi",
        ]

    probe_urls = list(cfg.health.probe_urls)
    probe_cpvs = [resolve_target_atom(cfg, p).lstrip("=") for p in cfg.health.probe_packages]
    if probe_urls or probe_cpvs:
        lines += [
            "",
            "echo '=== [2/2] Signer & upstream SRC_URI health probes ==='",
            "python3 - <<'PYEOF' || FAILURES+=('url-probes')",
            "import re, sys, urllib.error, urllib.request",
            "import portage",
            f"probe_urls = {probe_urls!r}",
            f"probe_cpvs = {probe_cpvs!r}",
            "db = portage.db[portage.root]['porttree'].dbapi",
            "urls = [('static', u) for u in probe_urls]",
            "for cpv in probe_cpvs:",
            "    raw = db.aux_get(cpv, ['SRC_URI'])[0]",
            "    found = sorted(set(re.findall(r'https?://[^\\s\\)]+', raw)))",
            "    if not found:",
            "        print(f'FAIL: no URLs found in SRC_URI for {cpv}')",
            "        sys.exit(1)",
            "    for u in found:",
            "        urls.append((cpv, u))",
            "failed = []",
            "for label, u in urls:",
            f"    req = urllib.request.Request(u, method='HEAD', headers={{'User-Agent': '{repo_name}-overlay-health/1.0'}})",
            "    try:",
            "        with urllib.request.urlopen(req, timeout=30) as r:",
            "            print(f'OK [{r.status}] ({label}) {u} -> {r.geturl()}')",
            "    except Exception as exc:",
            "        print(f'FAIL ({label}) {u}: {exc}')",
            "        failed.append(f'{label}: {u} ({exc})')",
            "if failed:",
            "    sys.exit(1)",
            "PYEOF",
        ]

    lines += [
        "",
        "python3 - <<'PYEOF'",
        "import json, pathlib",
        f"tsv = pathlib.Path({f'{log_dir}/health-failures.tsv'!r})",
        f"out = pathlib.Path({f'{log_dir}/health-failures.json'!r})",
        "items = []",
        "if tsv.is_file():",
        "    for line in tsv.read_text(encoding='utf-8').splitlines():",
        "        parts = line.split('\\t')",
        "        if len(parts) == 4:",
        "            items.append({'kind': parts[0], 'pkg': parts[1], 'slug': parts[1].replace('/', '-'), 'atom': parts[2], 'log_file': parts[3]})",
        "out.write_text(json.dumps(items, indent=2) + '\\n', encoding='utf-8')",
        "PYEOF",
        'if [[ "${#FAILURES[@]}" -gt 0 ]]; then',
        '  echo "=== OVERLAY HEALTH FAILURES (${#FAILURES[@]}) ==="',
        '  printf " - %s\\n" "${FAILURES[@]}"',
        "  exit 1",
        "fi",
        "echo 'OVERLAY_HEALTH_PASSED'",
    ]
    return "\n".join(lines) + "\n"


def render_pkgcheck_script(
    cfg: AutomationConfig,
    pkg: str,
    *,
    overlay_mount: str = "/overlay",
) -> str:
    """Render unified arch-agnostic pkgcheck script for Gentoo CI base image (with cold stage3 fallback)."""
    repo_name = cfg.overlay.name
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'case "$(uname -m)" in',
        '  x86_64)  GENTOO_ARCH="amd64"; BINHOST_SUBARCH="x86-64" ;;',
        '  aarch64) GENTOO_ARCH="arm64"; BINHOST_SUBARCH="arm64" ;;',
        '  *)       GENTOO_ARCH="$(uname -m)"; BINHOST_SUBARCH="$(uname -m)" ;;',
        "esac",
        "mkdir -p /etc/portage/repos.conf /etc/portage/binrepos.conf",
        'if [[ ! -d /var/db/repos/gentoo/metadata ]]; then',
        "  emerge-webrsync -q || { sleep 5; emerge-webrsync -q; }",
        "fi",
        "cat > /etc/portage/repos.conf/00-gentoo.conf <<'GENTOO'",
        "[DEFAULT]",
        "main-repo = gentoo",
        "",
        "[gentoo]",
        "location = /var/db/repos/gentoo",
        "auto-sync = no",
        "GENTOO",
        f"cat > /etc/portage/repos.conf/{repo_name}.conf <<'OVERLAY'",
        f"[{repo_name}]",
        f"location = {overlay_mount}",
        "priority = 100",
        "auto-sync = no",
        "OVERLAY",
        "if ! command -v pkgcheck >/dev/null 2>&1; then",
        f"  BINHOST_URI={shlex.quote(cfg.build.binhost_uri)}",
        '  if [[ "${GENTOO_ARCH}" != "amd64" ]]; then',
        '    BINHOST_URI="${BINHOST_URI/\\/amd64\\/binpackages\\///${GENTOO_ARCH}/binpackages/}"',
        '    BINHOST_URI="${BINHOST_URI/\\/x86-64\\///${BINHOST_SUBARCH}/}"',
        "  fi",
        "  cat > /etc/portage/binrepos.conf/gentoobinhost.conf <<BINHOST",
        "[gentoobinhost]",
        "priority = 1",
        "sync-uri = ${BINHOST_URI}",
        "verify-signature = false",
        "BINHOST",
        '  ACCEPT_LICENSE="*" CONFIG_PROTECT="-*" FEATURES="-sandbox -usersandbox -ipc-sandbox -network-sandbox -pid-sandbox -userfetch -merge-sync -binpkg-request-signature binpkg-ignore-signature -gpg-keepalive -parallel-fetch" \\',
        "    emerge --quiet --oneshot --noreplace --usepkg --getbinpkg --autounmask=y --autounmask-use=y --autounmask-write=y --autounmask-continue=y dev-util/pkgcheck",
        "fi",
        f"cd {shlex.quote(overlay_mount)}",
        f"exec pkgcheck scan --color n --exit error {shlex.quote(pkg)}",
    ]
    return "\n".join(lines) + "\n"


def render_repair_container_entrypoint(
    cfg: AutomationConfig,
    *,
    pkg: str,
    hot_scene: bool = False,
    python_target: str = "",
    live: bool = False,
    overlay_mount: str = "/overlay",
    prompt_mount: str = "/repair-prompt.md",
    merry_bin_mount: str = "/usr/local/bin/merry",
) -> str:
    """Render the container entrypoint script that bootstraps Gentoo (when cold) and execs Merry."""
    if hot_scene:
        lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "# Guarantee Portage tree exists even if ephemeral cache dir was cleared before hot-scene restore.",
            "if [[ ! -d /var/db/repos/gentoo/metadata ]]; then",
            "  emerge-webrsync -q || { sleep 5; emerge-webrsync -q; }",
            "fi",
            "# Committed hot-scene images may inherit FEATURES=buildpkg from build-test while /var/cache/binpkgs is :ro.",
            'echo \'FEATURES="${FEATURES} -buildpkg"\' >> /etc/portage/make.conf',
            "# Restart sccache daemon inside committed hot-scene containers when sccache is mounted or pre-baked.",
            'if [[ "${CI_ENABLE_SCCACHE:-0}" == "1" ]] && [[ -s /usr/local/bin/sccache && -x /usr/local/bin/sccache && -d /var/cache/sccache ]]; then',
            '  su -s /bin/bash portage -c "HOME=/var/tmp/portage SCCACHE_DIR=/var/cache/sccache SCCACHE_CACHE_SIZE=\\"${CI_SCCACHE_CACHE_SIZE:-30G}\\" SCCACHE_IDLE_TIMEOUT=0 /usr/local/bin/sccache --start-server" >/dev/null 2>&1 || true',
            "fi",
        ]
    else:
        lines = _render_portage_bootstrap(
            cfg,
            overlay_mount=overlay_mount,
            log_dir="/tmp/repair-logs",
            extra_dirs=(
                "/var/cache/binpkgs",
                "/var/cache/distfiles/git3-src",
                "/etc/portage/env",
                "/etc/portage/package.env",
            ),
            make_conf_lines=(
                'FEATURES="${FEATURES} -sandbox -usersandbox -ipc-sandbox -network-sandbox -pid-sandbox -userfetch -merge-sync -binpkg-request-signature binpkg-ignore-signature -gpg-keepalive -parallel-fetch parallel-install"',
            ),
        )
        lines += _render_concurrency_and_cache_setup(enable_compiler_caches=True)
        lines += [
            f"echo '{pkg} **' >> /etc/portage/package.accept_keywords/overlay",
            "echo 'FEATURES=\"test\"' > /etc/portage/env/run-tests.conf",
        ]
        spec = cfg.packages.get(pkg)
        if spec is not None:
            atom = resolve_target_atom(cfg, pkg, live=live)
            emerge_binpkg_opts = (
                f"--usepkg --getbinpkg --usepkg-exclude={shlex.quote(pkg)} --binpkg-changed-deps=y"
                if cfg.build.use_binhost
                else ""
            )
            emerge_common_opts = f'--verbose --oneshot --jobs="${{EMERGE_JOBS}}" --load-average="${{LOAD_AVG}}" {emerge_binpkg_opts}'.strip()
            lines += _render_target_portage_setup(
                spec,
                atom=atom,
                emerge_common_opts=emerge_common_opts,
                python_target=python_target,
            )

    lines += [
        f"if [ -d {shlex.quote(overlay_mount + '/.github/autobump/skills')} ]; then",
        "  mkdir -p /root/.config/merry",
        f"  ln -sfn {shlex.quote(overlay_mount + '/.github/autobump/skills')} /root/.config/merry/skills",
        "fi",
        f"cd {shlex.quote(overlay_mount)}",
        f"exec {shlex.quote(merry_bin_mount)} --sandbox off --trust-workspace yes --always-approve run --no-preferences - < {shlex.quote(prompt_mount)}",
    ]
    return "\n".join(lines) + "\n"
