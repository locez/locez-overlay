"""Persistent local CI cache maintenance & eviction (stdlib only, overlay-agnostic)."""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
DAY_SECONDS = 86400

_BINPKG_SUFFIXES = (".gpkg.tar", ".tbz2", ".xpak")
_BUILD_ID_RE = re.compile(r"-\d+$")
_MIN_LIVE_EBUILDS_FOR_DEAD_PRUNE = 1000


@dataclass(frozen=True)
class CachePrunePolicy:
    binpkgs_max_gb: float = 150.0
    binpkgs_target_gb: float = 110.0
    dead_binpkg_grace_days: float = 7.0
    distfiles_max_gb: float = 120.0
    distfiles_target_gb: float = 90.0
    distfiles_max_age_days: float = 60.0
    git_max_age_days: float = 90.0
    go_cache_max_gb: float = 5.0
    go_cache_target_gb: float = 3.0
    min_live_ebuilds: int = _MIN_LIVE_EBUILDS_FOR_DEAD_PRUNE
    use_ctime: bool = True

    def __post_init__(self) -> None:
        numeric_fields = (
            ("binpkgs_max_gb", self.binpkgs_max_gb),
            ("binpkgs_target_gb", self.binpkgs_target_gb),
            ("dead_binpkg_grace_days", self.dead_binpkg_grace_days),
            ("distfiles_max_gb", self.distfiles_max_gb),
            ("distfiles_target_gb", self.distfiles_target_gb),
            ("distfiles_max_age_days", self.distfiles_max_age_days),
            ("git_max_age_days", self.git_max_age_days),
            ("go_cache_max_gb", self.go_cache_max_gb),
            ("go_cache_target_gb", self.go_cache_target_gb),
            ("min_live_ebuilds", self.min_live_ebuilds),
        )
        for name, val in numeric_fields:
            if val < 0:
                raise ValueError(f"CachePrunePolicy.{name} must be >= 0, got {val}")
        for max_name, max_val, target_name, target_val in (
            ("binpkgs_max_gb", self.binpkgs_max_gb, "binpkgs_target_gb", self.binpkgs_target_gb),
            ("distfiles_max_gb", self.distfiles_max_gb, "distfiles_target_gb", self.distfiles_target_gb),
            ("go_cache_max_gb", self.go_cache_max_gb, "go_cache_target_gb", self.go_cache_target_gb),
        ):
            if target_val > max_val:
                raise ValueError(
                    f"CachePrunePolicy.{target_name} ({target_val}) must be <= {max_name} ({max_val})"
                )


@dataclass(frozen=True)
class _FileEntry:
    path: Path
    size: int
    mtime: float


def _safe_lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _dir_size_bytes(root: Path) -> int:
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            st = _safe_lstat(Path(dirpath) / name)
            if st is not None:
                total += st.st_size
    return total


def _remove_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        p = Path(dirpath)
        if p == root:
            continue
        try:
            p.rmdir()
        except OSError:
            pass


def _collect_live_ebuild_stems(roots: list[Path]) -> set[tuple[str, str, str]]:
    """Scan Portage tree + overlay roots for live (category, pn, pf) tuples."""
    live: set[tuple[str, str, str]] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            cat_entries = list(os.scandir(root))
        except OSError:
            continue
        for cat_entry in cat_entries:
            if not cat_entry.is_dir(follow_symlinks=False):
                continue
            cat = cat_entry.name
            if cat.startswith(".") or cat in ("metadata", "profiles", "eclass", "licenses", "scripts"):
                continue
            try:
                pkg_entries = list(os.scandir(cat_entry.path))
            except OSError:
                continue
            for pkg_entry in pkg_entries:
                if not pkg_entry.is_dir(follow_symlinks=False):
                    continue
                pn = pkg_entry.name
                try:
                    for item in os.scandir(pkg_entry.path):
                        if item.name.endswith(".ebuild") and item.is_file(follow_symlinks=False):
                            live.add((cat, pn, item.name[:-7]))
                except OSError:
                    continue
    return live


def _strip_binpkg_suffix(filename: str) -> str | None:
    for suffix in _BINPKG_SUFFIXES:
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return None


def _is_binpkg_live(cat: str, pn: str, filename: str, live_stems: set[tuple[str, str, str]]) -> bool:
    stem = _strip_binpkg_suffix(filename)
    if stem is None:
        return True
    if (cat, pn, stem) in live_stems:
        return True
    base = _BUILD_ID_RE.sub("", stem)
    return base != stem and (cat, pn, base) in live_stems


def _prune_binpkgs(
    binpkg_roots: list[Path],
    tree_roots: list[Path],
    policy: CachePrunePolicy,
    now: float,
) -> dict[str, Any]:
    existing_roots = [r for r in binpkg_roots if r.is_dir()]
    if not existing_roots:
        return {"before_mib": 0.0, "after_mib": 0.0, "deleted_dead": 0, "deleted_lru": 0, "reclaimed_mib": 0.0}

    entries: list[tuple[Path, _FileEntry]] = []
    other_bytes = 0
    for root in existing_roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            pdir = Path(dirpath)
            rel_parts = pdir.relative_to(root).parts
            for name in filenames:
                fpath = pdir / name
                if fpath.is_symlink():
                    continue
                st = _safe_lstat(fpath)
                if st is None:
                    continue
                if len(rel_parts) in (1, 2) and _strip_binpkg_suffix(name) is not None:
                    entries.append((root, _FileEntry(path=fpath, size=st.st_size, mtime=max(st.st_mtime, st.st_ctime) if policy.use_ctime else st.st_mtime)))
                else:
                    other_bytes += st.st_size

    before_bytes = other_bytes + sum(e.size for _, e in entries)
    if not entries:
        return {
            "before_mib": round(before_bytes / MIB, 1),
            "after_mib": round(before_bytes / MIB, 1),
            "deleted_dead": 0,
            "deleted_lru": 0,
            "reclaimed_mib": 0.0,
            "dead_prune_enabled": False,
        }

    live_stems = _collect_live_ebuild_stems(tree_roots)
    enable_dead_prune = len(live_stems) >= policy.min_live_ebuilds
    grace_cutoff = now - policy.dead_binpkg_grace_days * DAY_SECONDS

    deleted_dead = 0
    deleted_lru = 0
    reclaimed = 0
    survivors: list[tuple[Path, _FileEntry]] = []
    remaining_per_root: dict[Path, int] = {r: 0 for r in existing_roots}

    for root, entry in entries:
        rel_parts = entry.path.relative_to(root).parts
        if (
            len(rel_parts) == 3
            and enable_dead_prune
            and entry.mtime < grace_cutoff
            and not _is_binpkg_live(rel_parts[0], rel_parts[1], entry.path.name, live_stems)
        ):
            try:
                entry.path.unlink()
                deleted_dead += 1
                reclaimed += entry.size
                continue
            except OSError:
                pass
        survivors.append((root, entry))
        remaining_per_root[root] += 1

    current_bytes = before_bytes - reclaimed
    max_bytes = int(policy.binpkgs_max_gb * GIB)
    target_bytes = int(policy.binpkgs_target_gb * GIB)
    if current_bytes > max_bytes:
        survivors.sort(key=lambda item: (item[1].mtime, str(item[1].path)))
        for root, entry in survivors:
            if current_bytes <= target_bytes:
                break
            try:
                entry.path.unlink()
                deleted_lru += 1
                remaining_per_root[root] -= 1
                reclaimed += entry.size
                current_bytes -= entry.size
            except OSError:
                continue

    if deleted_dead or deleted_lru:
        for root in existing_roots:
            if remaining_per_root[root] == 0:
                pkg_index = root / "Packages"
                if pkg_index.is_file() and not pkg_index.is_symlink():
                    idx_st = _safe_lstat(pkg_index)
                    try:
                        pkg_index.unlink()
                        if idx_st is not None:
                            reclaimed += idx_st.st_size
                            current_bytes -= idx_st.st_size
                    except OSError:
                        pass
            _remove_empty_dirs(root)

    return {
        "before_mib": round(before_bytes / MIB, 1),
        "after_mib": round(max(0, current_bytes) / MIB, 1),
        "deleted_dead": deleted_dead,
        "deleted_lru": deleted_lru,
        "reclaimed_mib": round(reclaimed / MIB, 1),
        "dead_prune_enabled": enable_dead_prune,
    }


def _git_repo_latest_mtime(repo_dir: Path) -> float:
    latest = 0.0
    candidates = [
        repo_dir,
        repo_dir / "FETCH_HEAD",
        repo_dir / "HEAD",
        repo_dir / "packed-refs",
        repo_dir / "refs",
    ]
    refs_dir = repo_dir / "refs"
    if refs_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(refs_dir):
            for name in filenames:
                candidates.append(Path(dirpath) / name)
    for item in candidates:
        st = _safe_lstat(item)
        if st is not None and st.st_mtime > latest:
            latest = st.st_mtime
    return latest


def _prune_distfiles(
    distfiles_dir: Path,
    policy: CachePrunePolicy,
    now: float,
) -> dict[str, Any]:
    if not distfiles_dir.is_dir():
        return {
            "before_mib": 0.0,
            "after_mib": 0.0,
            "deleted_expired": 0,
            "deleted_lru": 0,
            "deleted_git_repos": 0,
            "reclaimed_mib": 0.0,
        }

    entries: list[_FileEntry] = []
    protected_names = {"layout.conf"}
    for item in distfiles_dir.iterdir():
        if item.name in protected_names or item.name.startswith(".") or item.name == "git3-src":
            continue
        if item.is_file() and not item.is_symlink():
            st = _safe_lstat(item)
            if st is not None:
                # wget/fetch preserves upstream Last-Modified in mtime; max(mtime, ctime) tracks local arrival time
                ts_val = max(st.st_mtime, st.st_ctime) if policy.use_ctime else st.st_mtime
                entries.append(_FileEntry(path=item, size=st.st_size, mtime=ts_val))

    before_bytes = sum(e.size for e in entries)
    age_cutoff = now - policy.distfiles_max_age_days * DAY_SECONDS
    deleted_expired = 0
    deleted_lru = 0
    reclaimed = 0
    survivors: list[_FileEntry] = []

    for entry in entries:
        if entry.mtime < age_cutoff:
            try:
                entry.path.unlink()
                deleted_expired += 1
                reclaimed += entry.size
                continue
            except OSError:
                pass
        survivors.append(entry)

    current_bytes = before_bytes - reclaimed
    max_bytes = int(policy.distfiles_max_gb * GIB)
    target_bytes = int(policy.distfiles_target_gb * GIB)
    if current_bytes > max_bytes:
        survivors.sort(key=lambda e: (e.mtime, str(e.path)))
        for entry in survivors:
            if current_bytes <= target_bytes:
                break
            try:
                entry.path.unlink()
                deleted_lru += 1
                reclaimed += entry.size
                current_bytes -= entry.size
            except OSError:
                continue

    git_dir = distfiles_dir / "git3-src"
    deleted_git_repos = 0
    git_reclaimed = 0
    if git_dir.is_dir():
        git_cutoff = now - policy.git_max_age_days * DAY_SECONDS
        for repo in git_dir.iterdir():
            if not repo.is_dir() or repo.name.startswith("."):
                continue
            if _git_repo_latest_mtime(repo) < git_cutoff:
                repo_size = _dir_size_bytes(repo)
                try:
                    shutil.rmtree(repo)
                    deleted_git_repos += 1
                    git_reclaimed += repo_size
                except OSError:
                    pass

    return {
        "before_mib": round(before_bytes / MIB, 1),
        "after_mib": round(max(0, current_bytes) / MIB, 1),
        "deleted_expired": deleted_expired,
        "deleted_lru": deleted_lru,
        "deleted_git_repos": deleted_git_repos,
        "reclaimed_mib": round((reclaimed + git_reclaimed) / MIB, 1),
        "git3_src_mib": round(_dir_size_bytes(git_dir) / MIB, 1),
    }


def _prune_lru_dir(root: Path, *, max_gb: float, target_gb: float) -> dict[str, Any]:
    if not root.is_dir():
        return {"before_mib": 0.0, "after_mib": 0.0, "deleted": 0, "reclaimed_mib": 0.0}

    entries: list[_FileEntry] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            fpath = Path(dirpath) / name
            if fpath.is_symlink():
                continue
            st = _safe_lstat(fpath)
            if st is not None:
                entries.append(_FileEntry(path=fpath, size=st.st_size, mtime=st.st_mtime))

    before_bytes = sum(e.size for e in entries)
    current_bytes = before_bytes
    deleted = 0
    reclaimed = 0
    max_bytes = int(max_gb * GIB)
    target_bytes = int(target_gb * GIB)

    if current_bytes > max_bytes:
        entries.sort(key=lambda e: (e.mtime, str(e.path)))
        for entry in entries:
            if current_bytes <= target_bytes:
                break
            try:
                entry.path.unlink()
                deleted += 1
                reclaimed += entry.size
                current_bytes -= entry.size
            except OSError:
                continue
        if deleted:
            _remove_empty_dirs(root)

    return {
        "before_mib": round(before_bytes / MIB, 1),
        "after_mib": round(max(0, current_bytes) / MIB, 1),
        "deleted": deleted,
        "reclaimed_mib": round(reclaimed / MIB, 1),
    }


def prune_local_cache(
    cache_root: Path,
    *,
    overlay_root: Path | None = None,
    policy: CachePrunePolicy | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Prune persistent local CI caches (binpkgs + binhost, distfiles, go-build) and report sizes."""
    pol = policy or CachePrunePolicy()
    ts = time.time() if now is None else now
    tree_roots = [cache_root / "gentoo-tree"]
    if overlay_root is not None:
        tree_roots.append(overlay_root)

    binpkg_roots = [cache_root / "binpkgs"]
    binhost_dir = cache_root / "binhost"
    if binhost_dir.is_dir():
        for repo_dir in sorted(binhost_dir.iterdir()):
            if repo_dir.is_dir() and not repo_dir.name.startswith("."):
                binpkg_roots.append(repo_dir)

    binpkgs = _prune_binpkgs(binpkg_roots, tree_roots, pol, ts)
    distfiles = _prune_distfiles(cache_root / "distfiles", pol, ts)
    go_build = _prune_lru_dir(
        cache_root / "go-build",
        max_gb=pol.go_cache_max_gb,
        target_gb=pol.go_cache_target_gb,
    )
    ccache_mib = round(_dir_size_bytes(cache_root / "ccache") / MIB, 1)
    sccache_mib = round(_dir_size_bytes(cache_root / "sccache") / MIB, 1)

    return {
        "cache_root": str(cache_root),
        "policy": asdict(pol),
        "binpkgs": binpkgs,
        "distfiles": distfiles,
        "go_build": go_build,
        "ccache_mib": ccache_mib,
        "sccache_mib": sccache_mib,
    }
