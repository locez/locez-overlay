"""Structured FailureContext bundle for notifications and AI repair agents."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import list_release_ebuilds

_TRUSTED_COMMENT_ASSOCIATIONS: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_TRUSTED_BOT_LOGINS: frozenset[str] = frozenset({"github-actions[bot]"})


def format_trusted_issue_comments(raw_comments: list[dict[str, Any]], *, max_chars: int = 8000) -> str:
    """Filter Issue/PR comments & inline review comments to trusted maintainers/bots and drop bare /ai-fix noise."""
    entries: list[tuple[str, str]] = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        login = str(user.get("login", "") or "")
        assoc = str(item.get("author_association", "") or "").upper()
        if assoc not in _TRUSTED_COMMENT_ASSOCIATIONS and login not in _TRUSTED_BOT_LOGINS:
            continue
        body = str(item.get("body", "") or "").strip()
        if not body or body == "/ai-fix":
            continue
        ts = str(item.get("created_at") or item.get("submitted_at") or "").strip()
        loc = ""
        path = str(item.get("path", "") or "").strip()
        if path:
            line = item.get("line") or item.get("original_line")
            loc = f" on `{path}:{line}`" if line else f" on `{path}`"
        header = f"### @{login or 'maintainer'}{loc}" + (f" ({ts})" if ts else "")
        entries.append((ts, f"{header}\n{body}"))
    if not entries:
        return ""
    entries.sort(key=lambda pair: pair[0])
    text = "\n\n".join(block for _, block in entries)
    if len(text) > max_chars:
        text = "...(older comments truncated)\n\n" + text[-(max_chars - 32) :]
    return text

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
    stage: str  # detect | bump | pkgcheck | build-test | arm64-build-test | pr-merge | weekly-live | weekly-health
    local_ver: str
    target_ver: str
    summary: str
    run_url: str = ""
    arch: str = ""
    ebuild_path: str = ""
    ebuild_content: str = ""
    git_diff: str = ""
    logs: dict[str, str] = field(default_factory=dict)
    issue_comments: str = ""
    python_target: str = ""
    live: bool = False
    package_files: list[str] = field(default_factory=list)
    metadata_xml: str = ""
    manifest_content: str = ""
    smoke_test_path: str = ""
    smoke_test_content: str = ""
    verification_feedback: str = ""
    repair_round: int = 1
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
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in known})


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
    arch: str = "",
    log_files: dict[str, Path] | None = None,
    issue_body: str = "",
    issue_comments: str = "",
    diff_base: str = "",
    python_target: str = "",
    live: bool = False,
    smoke_test_rel: str = "",
    max_log_chars: int = 8000,
) -> FailureContext:
    ebuild_path = ""
    ebuild_content = ""
    latest = _select_latest_ebuild(repo_root, pkg)
    if live:
        pn = pkg.split("/", 1)[1]
        live_eb = repo_root / pkg / f"{pn}-9999.ebuild"
        if live_eb.is_file():
            latest = live_eb
    if latest is not None:
        ebuild_path = str(latest.relative_to(repo_root))
        ebuild_content = latest.read_text(encoding="utf-8", errors="replace")[:12000]

    pdir = repo_root / pkg
    package_files: list[str] = []
    if pdir.is_dir():
        package_files = sorted(str(p.relative_to(repo_root)) for p in pdir.rglob("*") if p.is_file())[:40]
    meta_xml_path = pdir / "metadata.xml"
    metadata_xml = meta_xml_path.read_text(encoding="utf-8", errors="replace")[:3000] if meta_xml_path.is_file() else ""
    manifest_path = pdir / "Manifest"
    manifest_content = manifest_path.read_text(encoding="utf-8", errors="replace")[:3000] if manifest_path.is_file() else ""

    eff_smoke_rel = smoke_test_rel or f".github/smoke/{pkg}.sh"
    smoke_path = repo_root / eff_smoke_rel
    smoke_test_path = eff_smoke_rel if smoke_path.is_file() else ""
    smoke_test_content = smoke_path.read_text(encoding="utf-8", errors="replace")[:3000] if smoke_path.is_file() else ""

    git_diff = ""
    diff_targets = [pkg]
    if smoke_test_path:
        diff_targets.append(smoke_test_path)
    diff_cmd = ["git", "diff", f"{diff_base}...HEAD", "--", *diff_targets] if diff_base else ["git", "diff", "--", *diff_targets]
    try:
        res = subprocess.run(
            diff_cmd,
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
        arch=arch,
        ebuild_path=ebuild_path,
        ebuild_content=ebuild_content,
        git_diff=git_diff,
        logs=logs,
        issue_comments=issue_comments,
        python_target=python_target,
        live=live,
        package_files=package_files,
        metadata_xml=metadata_xml,
        manifest_content=manifest_content,
        smoke_test_path=smoke_test_path,
        smoke_test_content=smoke_test_content,
    )
