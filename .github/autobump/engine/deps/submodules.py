"""Git submodule resolver and stager for offline deps tarballs."""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urljoin

from ..common import BumpError, run
from .common import StageOutput

_SUBMODULE_HEADER_RE = re.compile(r'^\s*\[submodule\s+"([^"]+)"\]\s*$')
_KV_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*(.+?)\s*$")
_GITHUB_TAG_ARCHIVE_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/archive/refs/tags/(.+?)\.(?:tar\.(?:gz|xz|bz2|zst)|tgz|zip)$"
)
_GITHUB_ARCHIVE_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/archive/(.+?)\.(?:tar\.(?:gz|xz|bz2|zst)|tgz|zip)$"
)
_GITLAB_ARCHIVE_RE = re.compile(
    r"^(https?://[^/]+/.+?)/-/archive/([^/]+)/[^/]+\.(?:tar\.(?:gz|xz|bz2|zst)|tgz|zip)$"
)
_GITEA_ARCHIVE_RE = re.compile(
    r"^(https?://[^/]+/[^/]+/[^/]+)/archive/(.+?)\.(?:tar\.(?:gz|xz|bz2|zst)|tgz|zip)$"
)


def parse_gitmodules(text: str) -> list[tuple[str, str]]:
    """Return [(path, url), ...] entries declared in a .gitmodules file."""
    entries: list[tuple[str, str]] = []
    cur_path = ""
    cur_url = ""
    in_section = False

    def _flush() -> None:
        nonlocal cur_path, cur_url
        if in_section and cur_path and cur_url:
            entries.append((cur_path.strip("/"), cur_url))
        cur_path = ""
        cur_url = ""

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        hdr = _SUBMODULE_HEADER_RE.match(raw)
        if hdr:
            _flush()
            in_section = True
            continue
        if line.startswith("["):
            _flush()
            in_section = False
            continue
        if not in_section:
            continue
        kv = _KV_RE.match(raw)
        if not kv:
            continue
        key, val = kv.group(1).lower(), kv.group(2).strip().strip('"')
        if key == "path":
            cur_path = val
        elif key == "url":
            cur_url = val
    _flush()
    return entries


def infer_git_source_from_archive_url(src_url: str) -> tuple[str, str]:
    """Infer (git_repo_url, git_ref) from a standard GitHub/GitLab/Gitea source archive URL."""
    url = src_url.split("?", 1)[0].split("#", 1)[0]
    if m := _GITHUB_TAG_ARCHIVE_RE.match(url):
        owner, repo, tag = m.groups()
        return f"https://github.com/{owner}/{repo}.git", f"refs/tags/{tag}"
    if m := _GITHUB_ARCHIVE_RE.match(url):
        owner, repo, ref = m.groups()
        return f"https://github.com/{owner}/{repo}.git", ref
    if m := _GITLAB_ARCHIVE_RE.match(url):
        base, tag = m.groups()
        return f"{base}.git", f"refs/tags/{tag}"
    if m := _GITEA_ARCHIVE_RE.match(url):
        base, ref = m.groups()
        return f"{base}.git", ref
    return "", ""


def _resolve_submodule_url(repo_url: str, sub_url: str) -> str:
    if sub_url.startswith(("./", "../")):
        base = repo_url if repo_url.endswith("/") else f"{repo_url}/"
        return urljoin(base, sub_url)
    return sub_url


def _validate_submodule_path(src_root: Path, rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
        raise BumpError(f"Invalid submodule path '{rel_path}'")
    resolved_root = src_root.resolve()
    target = (resolved_root / rel_path).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise BumpError(f"Submodule path '{rel_path}' escapes source root {resolved_root}") from exc
    return target


def _fetch_git_commit_tree(repo_dir: Path, repo_url: str, git_ref: str) -> None:
    run(["git", "init", "-q"], cwd=repo_dir)
    res = run(
        ["git", "fetch", "--depth", "1", "--filter=blob:none", repo_url, git_ref],
        cwd=repo_dir,
        check=False,
    )
    if res.returncode != 0:
        run(["git", "fetch", "--depth", "1", repo_url, git_ref], cwd=repo_dir)


def _lookup_gitlink_sha(repo_dir: Path, sub_path: str) -> str:
    res = run(["git", "ls-tree", "FETCH_HEAD", "--", sub_path], cwd=repo_dir)
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "160000" and parts[1] == "commit":
            return parts[2]
    raise BumpError(f"Gitlink commit for submodule '{sub_path}' not found in FETCH_HEAD")


def stage_git_submodules(
    src_root: Path,
    stage_dir: Path,
    *,
    repo_url: str,
    git_ref: str,
    submodule_paths: tuple[str, ...] = (),
) -> StageOutput:
    """Fetch pinned git submodules into both `src_root/<path>` and `stage_dir/<src_root.name>/<path>`."""
    gitmodules_file = src_root / ".gitmodules"
    if not gitmodules_file.is_file():
        raise BumpError(f".gitmodules not found in {src_root}")
    if not repo_url or not git_ref:
        raise BumpError(
            "Resolving git submodules requires git_repo_url and git_ref (inferred from archive URL or config)"
        )

    declared = parse_gitmodules(gitmodules_file.read_text(encoding="utf-8"))
    if not declared:
        raise BumpError(f"No submodules declared in {gitmodules_file}")

    declared_map = dict(declared)
    if submodule_paths and submodule_paths != ("*",):
        missing = [p for p in submodule_paths if p.strip("/") not in declared_map]
        if missing:
            raise BumpError(f"Requested submodules not found in .gitmodules: {missing}")
        selected = [(p.strip("/"), declared_map[p.strip("/")]) for p in submodule_paths]
    else:
        selected = declared

    members: list[str] = []
    with tempfile.TemporaryDirectory(prefix="deps-submodules-") as tmp:
        work = Path(tmp)
        meta_repo = work / "meta"
        meta_repo.mkdir()
        _fetch_git_commit_tree(meta_repo, repo_url, git_ref)

        for idx, (sub_path, raw_url) in enumerate(selected):
            src_dest = _validate_submodule_path(src_root, sub_path)
            sub_sha = _lookup_gitlink_sha(meta_repo, sub_path)
            sub_url = _resolve_submodule_url(repo_url, raw_url)

            sub_repo = work / f"sub-{idx}"
            sub_repo.mkdir()
            sub_tar = work / f"sub-{idx}.tar"
            run(["git", "init", "-q"], cwd=sub_repo)
            run(["git", "fetch", "--depth", "1", sub_url, sub_sha], cwd=sub_repo)
            run(["git", "archive", "--format=tar", "-o", str(sub_tar), "FETCH_HEAD"], cwd=sub_repo)

            if src_dest.exists():
                shutil.rmtree(src_dest)
            src_dest.mkdir(parents=True, exist_ok=True)
            run(["tar", "-xf", str(sub_tar), "-C", str(src_dest)])

            stage_dest = stage_dir / src_root.name / sub_path
            if stage_dest.exists():
                shutil.rmtree(stage_dest)
            stage_dest.mkdir(parents=True, exist_ok=True)
            run(["tar", "-xf", str(sub_tar), "-C", str(stage_dest)])
            members.append(f"{src_root.name}/{sub_path}")

    return StageOutput(members=tuple(members))
