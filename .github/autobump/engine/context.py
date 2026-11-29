"""Structured FailureContext bundle for notifications and AI repair agents."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .common import list_release_ebuilds

_RUN_ID_RE = re.compile(r"/actions/runs/([0-9]+)\b")
_ISSUE_DETAIL_BLOCK_RE = re.compile(r"```\n(.*?)\n```", re.S)
_ISSUE_LOG_EXCERPT_RE = re.compile(
    r"<summary>Failure log excerpt \(tail\)</summary>\s*```(?:text)?\n(.*?)\n```",
    re.S,
)


def extract_issue_failure_info(issue_body: str) -> dict[str, str]:
    """Extract workflow run_id, summary detail, and log excerpt from a failure GitHub Issue body."""
    body = issue_body or ""
    info: dict[str, str] = {}
    run_m = _RUN_ID_RE.search(body)
    if run_m:
        info["run_id"] = run_m.group(1)
    detail_m = _ISSUE_DETAIL_BLOCK_RE.search(body)
    if detail_m:
        info["detail"] = detail_m.group(1).strip()
    log_m = _ISSUE_LOG_EXCERPT_RE.search(body)
    if log_m:
        info["log_excerpt"] = log_m.group(1).strip()
    return info


@dataclass
class FailureContext:
    pkg: str
    stage: str  # detect | bump | pkgcheck | build-test | pr-merge | weekly-health
    local_ver: str
    target_ver: str
    summary: str
    run_url: str = ""
    ebuild_path: str = ""
    ebuild_content: str = ""
    git_diff: str = ""
    logs: dict[str, str] = field(default_factory=dict)
    python_target: str = ""
    live: bool = False
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, ensure_ascii=False)

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json() + "\n", encoding="utf-8")
        return path

    @classmethod
    def from_file(cls, path: Path) -> FailureContext:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**data)


def _select_latest_ebuild(repo_root: Path, pkg: str) -> Path | None:
    releases = list_release_ebuilds(repo_root, pkg)
    if releases:
        return releases[-1][1]
    pn = pkg.split("/", 1)[1]
    live = repo_root / pkg / f"{pn}-9999.ebuild"
    return live if live.is_file() else None


def collect_failure_context(
    *,
    repo_root: Path,
    pkg: str,
    stage: str,
    local_ver: str,
    target_ver: str,
    summary: str,
    run_url: str = "",
    log_files: dict[str, Path] | None = None,
    issue_body: str = "",
    python_target: str = "",
    live: bool = False,
    max_log_chars: int = 8000,
) -> FailureContext:
    ebuild_path = ""
    ebuild_content = ""
    latest = _select_latest_ebuild(repo_root, pkg)
    if latest is not None:
        ebuild_path = str(latest.relative_to(repo_root))
        ebuild_content = latest.read_text(encoding="utf-8", errors="replace")[:12000]

    git_diff = ""
    try:
        res = subprocess.run(
            ["git", "diff", "--", pkg],
            cwd=str(repo_root),
            text=True,
            capture_output=True,
        )
        if res.returncode == 0:
            git_diff = res.stdout[:8000]
    except (OSError, subprocess.SubprocessError):
        pass

    logs: dict[str, str] = {}
    for name, lpath in (log_files or {}).items():
        if lpath.is_file():
            text = lpath.read_text(encoding="utf-8", errors="replace")
            logs[name] = text[-max_log_chars:]

    eff_summary = summary
    if issue_body:
        parsed = extract_issue_failure_info(issue_body)
        if parsed.get("detail") and parsed["detail"] not in eff_summary:
            eff_summary = f"{eff_summary}\n\n{parsed['detail']}"
        if parsed.get("log_excerpt") and not logs:
            logs["issue_log_excerpt"] = parsed["log_excerpt"][-max_log_chars:]

    return FailureContext(
        pkg=pkg,
        stage=stage,
        local_ver=local_ver,
        target_ver=target_ver,
        summary=eff_summary,
        run_url=run_url,
        ebuild_path=ebuild_path,
        ebuild_content=ebuild_content,
        git_diff=git_diff,
        logs=logs,
        python_target=python_target,
        live=live,
    )
