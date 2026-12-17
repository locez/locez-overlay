"""Node.js / npm prebuilt static asset stager for offline deps tarballs."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from ..common import BumpError, run
from .common import StageOutput

_NPM_SCRIPT_RE = re.compile(r"^[A-Za-z0-9:._-]+$")


def _resolve_subpath(root: Path, rel_path: str, label: str) -> Path:
    cleaned = rel_path.strip()
    if cleaned in ("", "."):
        return root.resolve()
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise BumpError(f"Invalid {label} '{rel_path}'")
    resolved_root = root.resolve()
    target = (resolved_root / cleaned).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise BumpError(f"{label} '{rel_path}' escapes {resolved_root}") from exc
    return target


def stage_node_dist(
    src_root: Path,
    stage_dir: Path,
    *,
    project_dir: str,
    script: str = "build",
    dist_dir: str = "dist",
) -> StageOutput:
    """Run `npm ci && npm run <script>` and stage only the built `dist_dir` under `stage_dir/<src_root.name>/...`."""
    if not script or not _NPM_SCRIPT_RE.match(script):
        raise BumpError(f"Invalid node_build script name '{script}'")
    if not dist_dir or not dist_dir.strip():
        raise BumpError("node_build dist_dir must be a non-empty relative path")

    node_root = _resolve_subpath(src_root, project_dir, "node_build.dir")
    pkg_json = node_root / "package.json"
    if not pkg_json.is_file():
        raise BumpError(f"package.json not found in {node_root}")

    dist_path = _resolve_subpath(node_root, dist_dir, "node_build.dist_dir")
    if dist_path == node_root:
        raise BumpError("node_build.dist_dir must point to a subdirectory, not the project root itself")

    with tempfile.TemporaryDirectory(prefix="deps-npm-cache-") as npm_cache:
        env = dict(os.environ)
        env["npm_config_cache"] = npm_cache
        has_lock = (node_root / "package-lock.json").is_file() or (node_root / "npm-shrinkwrap.json").is_file()
        install_cmd = ["npm", "ci"] if has_lock else ["npm", "install", "--no-audit", "--no-fund"]
        run(install_cmd, cwd=node_root, env=env)
        run(["npm", "run", script], cwd=node_root, env=env)

    if not dist_path.is_dir() or not any(dist_path.iterdir()):
        raise BumpError(f"node_build did not produce any files in {dist_path}")

    rel_dist = dist_path.relative_to(src_root.resolve()).as_posix()
    stage_dest = stage_dir / src_root.name / rel_dist
    if stage_dest.exists():
        shutil.rmtree(stage_dest)
    stage_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(dist_path, stage_dest)

    return StageOutput(members=(f"{src_root.name}/{rel_dist}",))
