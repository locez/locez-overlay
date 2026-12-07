"""Unified Gentoo container runtime, cache resolver, pkgcheck, and build-test execution.

Single source of truth for ALL Docker / Gentoo CI container operations (build-test,
health-check, clean pkgcheck, AI repair base image resolution, cache layout, timeouts,
ownership sanitization, and daily local cache eviction).
"""

from __future__ import annotations

import datetime
import fcntl
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .builder import (
    render_container_test_script,
    render_health_check_script,
    render_pkgcheck_script,
    resolve_target_atom,
)
from .repair_diag import classify_verification_failure
from .schema import AutomationConfig

RunFn = Callable[..., subprocess.CompletedProcess[str]]

CONTAINER_BUILD_ENV_KEYS: tuple[str, ...] = (
    "CI_MAKE_JOBS",
    "CI_EMERGE_JOBS",
    "CI_LOAD_AVERAGE",
    "CI_HEAVY_MAKE_JOBS",
    "CI_ENABLE_CCACHE",
    "CI_CCACHE_MAXSIZE",
    "CI_ENABLE_SCCACHE",
    "CI_SCCACHE_CACHE_SIZE",
    "CI_ENABLE_GOCACHE",
)


def _detect_arch(env: Mapping[str, str]) -> str:
    raw = (env.get("RUNNER_ARCH") or platform.machine() or "x86_64").strip().lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    return "x64"


def _utc_day() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _utc_week() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-W%V")


def _can_write_dir(path: Path) -> bool:
    if path.is_dir() and os.access(path, os.W_OK):
        return True
    if path.is_dir():
        res = subprocess.run(["sudo", "-n", "test", "-w", str(path)], check=False, capture_output=True)
        return res.returncode == 0
    return False


def _ensure_dir(path: Path) -> None:
    if path.is_dir():
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        subprocess.run(["sudo", "-n", "mkdir", "-p", str(path)], check=False, capture_output=True)


@dataclass(frozen=True)
class CacheLayout:
    mode: Literal["local", "actions"]
    arch: str
    is_self_hosted: bool
    is_self_hosted_x64: bool
    is_self_hosted_arm64: bool
    day: str
    week: str
    cache_root: Path
    tree_dir: Path
    binpkg_dir: Path
    binhost_dir: Path | None = None
    distfiles_dir: Path | None = None
    ccache_dir: Path | None = None
    sccache_bin: Path | None = None
    sccache_dir: Path | None = None
    go_cache_dir: Path | None = None
    tools_dir: Path | None = None

    def build_env(self, source_env: Mapping[str, str] | None = None) -> dict[str, str]:
        env = source_env if source_env is not None else os.environ
        out: dict[str, str] = {}
        if self.is_self_hosted_x64:
            out["CI_MAKE_JOBS"] = env.get("GENTOO_CI_MAKE_JOBS", "4").strip() or "4"
            out["CI_EMERGE_JOBS"] = env.get("GENTOO_CI_EMERGE_JOBS", "1").strip() or "1"
            out["CI_LOAD_AVERAGE"] = env.get("GENTOO_CI_LOAD_AVERAGE", "4").strip() or "4"
            out["CI_HEAVY_MAKE_JOBS"] = env.get("GENTOO_CI_HEAVY_MAKE_JOBS", "2").strip() or "2"
            out["CI_CCACHE_MAXSIZE"] = env.get("GENTOO_CI_CCACHE_SIZE", "50G").strip() or "50G"
            out["CI_SCCACHE_CACHE_SIZE"] = env.get("GENTOO_CI_SCCACHE_SIZE", "30G").strip() or "30G"
        for key in CONTAINER_BUILD_ENV_KEYS:
            val = env.get(key, "").strip()
            if val:
                out[key] = val
        return out

    def to_cache_keys(self, *, pkg: str = "", python_target: str = "", run_id: str = "", run_attempt: str = "") -> dict[str, str]:
        py_tag = python_target or "default"
        slug = pkg.replace("/", "-").replace(":", "-") if pkg else "overlay-health"
        arch_tag = "X64" if self.arch == "x64" else "ARM64"
        prefix = f"gentoo-binpkgs-v2-{arch_tag}-{self.week}-{py_tag}-"
        suffix = f"{slug}-{run_id or 'local'}-{run_attempt or '1'}"
        return {
            "day": self.day,
            "cache_mode": self.mode,
            "is_self_hosted_x64": "true" if self.is_self_hosted_x64 else "false",
            "is_self_hosted_arm64": "true" if self.is_self_hosted_arm64 else "false",
            "cache_root": str(self.cache_root),
            "tree_dir": str(self.tree_dir),
            "tree_ready": "true" if (self.tree_dir / "metadata").is_dir() else "false",
            "binpkg_dir": str(self.binpkg_dir),
            "tree_key": f"gentoo-tree-v1-{self.day}",
            "binpkg_prefix": prefix,
            "binpkg_save_key": f"{prefix}{suffix}",
        }


def resolve_cache_layout(
    source_env: Mapping[str, str] | None = None,
    *,
    temp_root: Path | None = None,
    tree_dir: Path | None = None,
    binpkg_dir: Path | None = None,
    create_dirs: bool = True,
) -> CacheLayout:
    """Resolve persistent local X64 cache vs ephemeral actions/cache layout."""
    env = source_env if source_env is not None else os.environ
    arch = _detect_arch(env)
    is_self_hosted = env.get("RUNNER_ENVIRONMENT", "").strip() == "self-hosted"
    is_self_hosted_x64 = is_self_hosted and arch == "x64"
    is_self_hosted_arm64 = is_self_hosted and arch == "arm64"
    day = _utc_day()
    week = _utc_week()

    local_base = Path(env.get("GENTOO_CI_CACHE_DIR", "/work/gentoo-ci-cache").strip() or "/work/gentoo-ci-cache")
    use_local = False
    if is_self_hosted_x64:
        if _can_write_dir(local_base):
            use_local = True
        elif create_dirs and local_base.parent.is_dir():
            if os.access(local_base.parent, os.W_OK):
                local_base.mkdir(parents=True, exist_ok=True)
                use_local = True
            else:
                res = subprocess.run(["sudo", "-n", "mkdir", "-p", str(local_base)], check=False, capture_output=True)
                if res.returncode == 0:
                    subprocess.run(
                        ["sudo", "-n", "chown", f"{os.getuid()}:{os.getgid()}", str(local_base)],
                        check=False,
                        capture_output=True,
                    )
                    use_local = True

    if use_local:
        if create_dirs:
            for sub in ("gentoo-tree", "binpkgs", "binhost", "distfiles/git3-src", "ccache", "sccache", "go-build", "tools"):
                _ensure_dir(local_base / sub)
        tools_dir = local_base / "tools"
        sccache_candidate = tools_dir / "sccache"
        return CacheLayout(
            mode="local",
            arch=arch,
            is_self_hosted=is_self_hosted,
            is_self_hosted_x64=True,
            is_self_hosted_arm64=False,
            day=day,
            week=week,
            cache_root=local_base,
            tree_dir=tree_dir or (local_base / "gentoo-tree"),
            binpkg_dir=binpkg_dir or (local_base / "binpkgs"),
            binhost_dir=local_base / "binhost",
            distfiles_dir=local_base / "distfiles",
            ccache_dir=local_base / "ccache",
            sccache_bin=sccache_candidate if sccache_candidate.is_file() else None,
            sccache_dir=local_base / "sccache",
            go_cache_dir=local_base / "go-build",
            tools_dir=tools_dir,
        )

    base_tmp = temp_root or Path(env.get("RUNNER_TEMP", "").strip() or tempfile.gettempdir())
    cache_root = base_tmp / "gentoo-cache"
    eff_tree = tree_dir or (cache_root / "gentoo-tree")
    eff_binpkg = binpkg_dir or (cache_root / "binpkgs")
    if create_dirs:
        eff_tree.mkdir(parents=True, exist_ok=True)
        eff_binpkg.mkdir(parents=True, exist_ok=True)
    return CacheLayout(
        mode="actions",
        arch=arch,
        is_self_hosted=is_self_hosted,
        is_self_hosted_x64=is_self_hosted_x64,
        is_self_hosted_arm64=is_self_hosted_arm64,
        day=day,
        week=week,
        cache_root=cache_root,
        tree_dir=eff_tree,
        binpkg_dir=eff_binpkg,
    )


@dataclass(frozen=True)
class SandboxRunResult:
    returncode: int
    image: str
    prebaked: bool
    failure_image: str = ""
    timed_out: bool = False
    save_tree: bool = False
    save_binpkgs: bool = False
    log_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "returncode": self.returncode,
            "image": self.image,
            "prebaked": self.prebaked,
            "failure_image": self.failure_image,
            "timed_out": self.timed_out,
            "save_tree": self.save_tree,
            "save_binpkgs": self.save_binpkgs,
            "log_dir": self.log_dir,
        }


@dataclass(frozen=True)
class PkgcheckResult:
    returncode: int
    is_infra_error: bool
    reason: str
    image: str
    log_file: str


def _read_text_quiet(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _write_stamp_quiet(path: Path, value: str) -> None:
    try:
        path.write_text(f"{value}\n", encoding="utf-8")
    except OSError:
        subprocess.run(
            ["sudo", "-n", "tee", str(path)],
            input=f"{value}\n",
            text=True,
            check=False,
            capture_output=True,
        )


def _tree_timestamp(tree_dir: Path) -> int:
    stamp = tree_dir / "metadata" / "timestamp.chk"
    try:
        return int(stamp.stat().st_mtime)
    except OSError:
        return 0


def _count_binpkgs(binpkg_dir: Path) -> tuple[int, int]:
    if not binpkg_dir.is_dir():
        return 0, 0
    count = 0
    total_bytes = 0
    for root, _dirs, files in os.walk(binpkg_dir):
        for fname in files:
            fp = Path(root) / fname
            try:
                total_bytes += fp.lstat().st_size
            except OSError:
                pass
            if fname.endswith(".gpkg.tar"):
                count += 1
    return count, total_bytes // (1024 * 1024)


class GentooSandbox:
    """Single Docker/Gentoo execution runtime shared by build-test, health-check, pkgcheck, and AI repair."""

    def __init__(
        self,
        cfg: AutomationConfig,
        layout: CacheLayout,
        *,
        runner: RunFn = subprocess.run,
        temp_root: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.layout = layout
        self.runner = runner
        self.temp_root = temp_root or Path(os.environ.get("RUNNER_TEMP", "").strip() or tempfile.gettempdir())

    def resolve_image(self, *, refresh_daily: bool = False) -> tuple[str, bool]:
        """Resolve pre-baked GHCR CI base image, transparently falling back to stage3_image."""
        ci_img = self.cfg.build.ci_base_image.strip()
        fallback = self.cfg.build.stage3_image.strip()
        if ci_img:
            insp = self.runner(
                ["docker", "image", "inspect", "--format", "{{.Created}}", ci_img],
                check=False,
                capture_output=True,
                text=True,
            )
            has_local = insp.returncode == 0
            created_day = (insp.stdout or "").strip()[:10] if has_local else ""
            stale_self_hosted = bool(
                has_local and self.layout.is_self_hosted and created_day and created_day < self.layout.day
            )
            if refresh_daily or not has_local or stale_self_hosted:
                pull_res = self.runner(["docker", "pull", ci_img], check=False, capture_output=True)
                if pull_res.returncode == 0:
                    return ci_img, True
            if has_local:
                return ci_img, True
        if refresh_daily:
            self.runner(["docker", "pull", fallback], check=False, capture_output=True)
        return fallback, False

    def ensure_merry_binary(self, *, prebaked: bool, requested_version: str = "", temp_dir: Path) -> Path | None:
        """Return host merry binary path to mount, or None if using the binary pre-baked inside the image."""
        if prebaked and not requested_version:
            return None
        arch = self.layout.arch
        stamp_val = f"{requested_version or f'latest-{self.layout.day}'}-{arch}"
        if self.layout.tools_dir is not None and os.access(self.layout.tools_dir, os.W_OK):
            cached = self.layout.tools_dir / "merry"
            stamp_file = self.layout.tools_dir / ".merry-version"
            if cached.is_file() and os.access(cached, os.X_OK) and _read_text_quiet(stamp_file) == stamp_val:
                return cached
            dl_dir = temp_dir / "merry-dl"
            dl_dir.mkdir(parents=True, exist_ok=True)
            self._download_merry(dl_dir, requested_version)
            try:
                staged = cached.with_name(f"merry.tmp.{os.getpid()}")
                shutil.copy2(dl_dir / "merry", staged)
                staged.chmod(0o755)
                staged.replace(cached)
                _write_stamp_quiet(stamp_file, stamp_val)
                return cached
            except OSError:
                return dl_dir / "merry"

        dl_dir = temp_dir / "merry-bin"
        dl_dir.mkdir(parents=True, exist_ok=True)
        self._download_merry(dl_dir, requested_version)
        return dl_dir / "merry"

    def _download_merry(self, dest_dir: Path, requested_version: str) -> None:
        env = {
            **os.environ,
            "MERRY_INSTALL_DIR": str(dest_dir),
            "MERRY_VERSION": requested_version,
        }
        res = self.runner(
            ["bash", "-ceu", "curl -fsSL https://github.com/locez/merry/releases/latest/download/install.sh | sh"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to download Merry binary: {(res.stderr or res.stdout or '')[-500:]}")

    def fix_host_ownership(self, paths: Sequence[Path], image: str) -> None:
        if os.geteuid() == 0:
            return
        existing = [p for p in paths if p.exists()]
        if not existing:
            return
        uid_gid = f"{os.getuid()}:{os.getgid()}"
        res = self.runner(
            ["sudo", "-n", "chown", "-R", uid_gid, *(str(p) for p in existing)],
            check=False,
            capture_output=True,
        )
        if res.returncode == 0:
            return
        mounts: list[str] = []
        inner: list[str] = []
        for idx, host_path in enumerate(existing):
            mounts.extend(["-v", f"{host_path.resolve()}:/fix-{idx}"])
            inner.append(f"/fix-{idx}")
        self.runner(
            ["docker", "run", "--rm", *mounts, image, "chown", "-R", uid_gid, *inner],
            check=False,
            capture_output=True,
        )

    def sanitize_log_dir(self, log_dir: Path, image: str) -> None:
        if not log_dir.is_dir():
            return
        self.fix_host_ownership([log_dir], image)
        # Replace ':' in Portage log filenames bottom-up so nested dirs never invalidate child paths.
        for path in sorted(log_dir.rglob("*:*"), key=lambda p: len(p.parts), reverse=True):
            new_path = path.with_name(path.name.replace(":", "_"))
            try:
                path.replace(new_path)
            except OSError:
                pass

    def remove_images(self, *tags: str) -> None:
        for tag in tags:
            if tag:
                self.runner(["docker", "rmi", "-f", tag], check=False, capture_output=True)

    def _run_daily_local_prune(self, image: str) -> None:
        if self.layout.mode != "local":
            return
        prune_stamp = self.layout.cache_root / ".prune-date"
        if _read_text_quiet(prune_stamp) == self.layout.day:
            return
        lock_path = self.layout.cache_root / ".ci-maint.lock"
        lock_fh = None
        try:
            lock_fh = lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            main_py = self.cfg.repo_root / ".github" / "autobump" / "main.py"
            if os.geteuid() == 0:
                cmd = ["python3", str(main_py), "--repo", str(self.cfg.repo_root), "prune-cache", "--cache-root", str(self.layout.cache_root)]
            elif self.runner(["sudo", "-n", "true"], check=False, capture_output=True).returncode == 0:
                cmd = ["sudo", "-n", "env", "PYTHONDONTWRITEBYTECODE=1", "python3", str(main_py), "--repo", str(self.cfg.repo_root), "prune-cache", "--cache-root", str(self.layout.cache_root)]
            else:
                cmd = [
                    "docker", "run", "--rm",
                    "-e", "PYTHONDONTWRITEBYTECODE=1",
                    "-v", f"{self.layout.cache_root.resolve()}:/cache",
                    "-v", f"{self.cfg.repo_root.resolve()}:/overlay:ro",
                    image,
                    "python3", "/overlay/.github/autobump/main.py", "--repo", "/overlay", "prune-cache", "--cache-root", "/cache",
                ]
            res = self.runner(cmd, check=False, capture_output=True, text=True)
            if res.returncode == 0:
                _write_stamp_quiet(prune_stamp, self.layout.day)
        except OSError:
            pass
        finally:
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass

    def _run_container_with_timeout(
        self,
        docker_cmd: list[str],
        *,
        cname: str,
        console_log: Path,
        timeout_seconds: int,
    ) -> tuple[int, bool]:
        console_log.parent.mkdir(parents=True, exist_ok=True)
        timed_out = False
        if self.runner is not subprocess.run:
            # Dependency-injected test runner path
            res = self.runner(docker_cmd, check=False, capture_output=True, text=True, timeout=timeout_seconds)
            combined = (res.stdout or "") + (res.stderr or "")
            console_log.write_text(combined, encoding="utf-8")
            return res.returncode, False

        with console_log.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(
                docker_cmd,
                cwd=str(self.cfg.repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            try:
                import threading

                def _pump() -> None:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                        log_fh.write(line)
                        log_fh.flush()

                t = threading.Thread(target=_pump, daemon=True)
                t.start()
                try:
                    rc = proc.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    self.runner(["docker", "stop", "-t", "15", cname], check=False, capture_output=True)
                    try:
                        rc = proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        rc = proc.wait()
                    rc = 124
                finally:
                    t.join(timeout=15)
            finally:
                proc.stdout.close()
        return rc, timed_out

    def run_build_test(
        self,
        *,
        mode: Literal["build-test", "health-check"] = "build-test",
        pkg: str = "",
        live: bool = False,
        python_target: str = "",
        log_dir: Path,
        distdir: Path | None = None,
        save_failure_image: str = "",
        timeout_seconds: int = 3600,
        tree_cache_hit: bool = False,
        source_env: Mapping[str, str] | None = None,
    ) -> SandboxRunResult:
        """Execute Gentoo build-test or full-overlay health-check inside the unified sandbox."""
        log_dir.mkdir(parents=True, exist_ok=True)
        env = source_env if source_env is not None else os.environ

        before_binpkgs = 0
        if mode == "build-test" and self.layout.mode == "actions":
            before_binpkgs, _ = _count_binpkgs(self.layout.binpkg_dir)

        needs_tree_sync = False
        before_tree_ts = 0
        tree_stamp = self.layout.cache_root / ".tree-sync-date"
        if self.layout.mode == "local":
            before_tree_ts = _tree_timestamp(self.layout.tree_dir)
            last_sync = _read_text_quiet(tree_stamp)
            if last_sync != self.layout.day or not (self.layout.tree_dir / "metadata").is_dir():
                needs_tree_sync = True

        image, prebaked = self.resolve_image(refresh_daily=needs_tree_sync)
        if needs_tree_sync:
            self.runner(["docker", "image", "prune", "-f"], check=False, capture_output=True)

        if mode == "health-check":
            script_text = render_health_check_script(self.cfg, overlay_mount="/overlay", log_dir="/health-logs")
        else:
            spec = self.cfg.get_package(pkg)
            atom = resolve_target_atom(self.cfg, pkg, live=live)
            script_text = render_container_test_script(
                self.cfg,
                spec,
                atom=atom,
                overlay_mount="/overlay",
                log_dir="/build-logs",
                python_target=python_target,
            )

        keep_container = bool(save_failure_image and mode == "build-test")
        cname = f"gentoo-{mode}-{uuid.uuid4().hex[:10]}"
        failure_img_out = ""
        rc = 1
        timed_out = False

        with tempfile.TemporaryDirectory(prefix=f"gentoo-{mode}-", dir=str(self.temp_root)) as tmp:
            script_path = Path(tmp) / "run-gentoo.sh"
            script_path.write_text(script_text, encoding="utf-8")
            script_path.chmod(0o755)

            docker_cmd: list[str] = ["docker", "run"]
            if not keep_container:
                docker_cmd.append("--rm")
            docker_cmd.extend(["--name", cname])

            docker_env = self.layout.build_env(env)
            if needs_tree_sync:
                docker_env["CI_FORCE_TREE_SYNC"] = "1"
            if mode == "build-test" and self.layout.mode == "local":
                docker_env.setdefault("CI_ENABLE_CCACHE", "1")
                docker_env.setdefault("CI_ENABLE_GOCACHE", "1")
                if prebaked or (self.layout.sccache_bin and self.layout.sccache_bin.is_file()):
                    docker_env.setdefault("CI_ENABLE_SCCACHE", "1")

            for k, v in sorted(docker_env.items()):
                docker_cmd.extend(["-e", f"{k}={v}"])

            docker_cmd.extend(
                [
                    "-v", f"{self.cfg.repo_root.resolve()}:/overlay:ro",
                    "-v", f"{script_path.resolve()}:/run-gentoo.sh:ro",
                    "-v", f"{self.layout.tree_dir.resolve()}:/var/db/repos/gentoo",
                ]
            )
            if mode == "health-check":
                docker_cmd.extend(["-v", f"{log_dir.resolve()}:/health-logs"])
            else:
                docker_cmd.extend(
                    [
                        "-v", f"{log_dir.resolve()}:/build-logs",
                        "-v", f"{self.layout.binpkg_dir.resolve()}:/var/cache/binpkgs",
                    ]
                )
                if self.layout.mode == "local":
                    assert self.layout.binhost_dir and self.layout.distfiles_dir and self.layout.ccache_dir and self.layout.go_cache_dir
                    if distdir is not None and distdir.is_dir():
                        docker_cmd.extend(["-v", f"{distdir.resolve()}:/seed-distfiles:ro"])
                    docker_cmd.extend(
                        [
                            "-v", f"{self.layout.binhost_dir.resolve()}:/var/cache/binhost",
                            "-v", f"{self.layout.distfiles_dir.resolve()}:/var/cache/distfiles",
                            "-v", f"{self.layout.ccache_dir.resolve()}:/var/cache/ccache",
                            "-v", f"{self.layout.go_cache_dir.resolve()}:/var/cache/go-build",
                        ]
                    )
                    if self.layout.sccache_dir is not None and self.layout.sccache_dir.is_dir():
                        docker_cmd.extend(["-v", f"{self.layout.sccache_dir.resolve()}:/var/cache/sccache"])
                        if not prebaked and self.layout.sccache_bin is not None and self.layout.sccache_bin.is_file():
                            docker_cmd.extend(["-v", f"{self.layout.sccache_bin.resolve()}:/usr/local/bin/sccache:ro"])
                elif distdir is not None and distdir.is_dir():
                    docker_cmd.extend(["-v", f"{distdir.resolve()}:/var/cache/distfiles"])

            docker_cmd.extend([image, "bash", "/run-gentoo.sh"])

            try:
                rc, timed_out = self._run_container_with_timeout(
                    docker_cmd,
                    cname=cname,
                    console_log=log_dir / "console.log",
                    timeout_seconds=timeout_seconds,
                )
                if keep_container and rc != 0:
                    self.runner(["docker", "rmi", "-f", save_failure_image], check=False, capture_output=True)
                    commit_res = self.runner(["docker", "commit", cname, save_failure_image], check=False, capture_output=True)
                    if commit_res.returncode == 0:
                        failure_img_out = save_failure_image
            finally:
                if keep_container or timed_out:
                    self.runner(["docker", "rm", "-f", cname], check=False, capture_output=True)

        self.sanitize_log_dir(log_dir, image)
        if self.layout.mode == "actions":
            self.fix_host_ownership([self.layout.cache_root], image)

        save_tree = False
        save_binpkgs = False
        if self.layout.mode == "local":
            if needs_tree_sync and (self.layout.tree_dir / "metadata").is_dir():
                if _tree_timestamp(self.layout.tree_dir) > before_tree_ts or rc == 0:
                    _write_stamp_quiet(tree_stamp, self.layout.day)
            self._run_daily_local_prune(image)
        else:
            save_tree = (not tree_cache_hit) and (self.layout.tree_dir / "metadata").is_dir()
            if mode == "build-test":
                limit_mb = 2048 if self.layout.is_self_hosted_arm64 else 4096
                after_binpkgs, binpkg_mb = _count_binpkgs(self.layout.binpkg_dir)
                save_binpkgs = after_binpkgs > before_binpkgs and binpkg_mb <= limit_mb

        return SandboxRunResult(
            returncode=rc,
            image=image,
            prebaked=prebaked,
            failure_image=failure_img_out,
            timed_out=timed_out,
            save_tree=save_tree,
            save_binpkgs=save_binpkgs,
            log_dir=str(log_dir),
        )

    def run_pkgcheck(self, pkg: str, log_file: Path, *, timeout_seconds: int = 600) -> PkgcheckResult:
        """Run clean arch-agnostic pkgcheck inside the unified Gentoo CI base image."""
        log_file.parent.mkdir(parents=True, exist_ok=True)
        image, _prebaked = self.resolve_image(refresh_daily=False)
        script_text = render_pkgcheck_script(self.cfg, pkg, overlay_mount="/overlay")
        cname = f"gentoo-pkgcheck-{uuid.uuid4().hex[:10]}"

        with tempfile.TemporaryDirectory(prefix="gentoo-pkgcheck-", dir=str(self.temp_root)) as tmp:
            script_path = Path(tmp) / "run-pkgcheck.sh"
            script_path.write_text(script_text, encoding="utf-8")
            script_path.chmod(0o755)

            docker_cmd = [
                "docker", "run", "--rm", "--name", cname,
                "-v", f"{self.cfg.repo_root.resolve()}:/overlay:ro",
                "-v", f"{script_path.resolve()}:/run-pkgcheck.sh:ro",
            ]
            if (self.layout.tree_dir / "metadata").is_dir():
                docker_cmd.extend(["-v", f"{self.layout.tree_dir.resolve()}:/var/db/repos/gentoo:ro"])
            docker_cmd.extend([image, "bash", "/run-pkgcheck.sh"])

            rc, timed_out = self._run_container_with_timeout(
                docker_cmd,
                cname=cname,
                console_log=log_file,
                timeout_seconds=timeout_seconds,
            )
            if timed_out:
                self.runner(["docker", "rm", "-f", cname], check=False, capture_output=True)

        if rc == 0:
            return PkgcheckResult(returncode=0, is_infra_error=False, reason="", image=image, log_file=str(log_file))

        verdict = classify_verification_failure(pkgcheck_log=log_file)
        if verdict["kind"] == "infra":
            return PkgcheckResult(
                returncode=125,
                is_infra_error=True,
                reason=verdict["reason"],
                image=image,
                log_file=str(log_file),
            )
        return PkgcheckResult(returncode=rc, is_infra_error=False, reason="", image=image, log_file=str(log_file))
