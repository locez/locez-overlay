"""Canonical Git branch/commit/PR/auto-merge delivery helper for CI workflows."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .common import BumpError, run, run_with_retry
from .notify import close_github_failure_issue, notify_event
from .schema import AutomationConfig

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def _run_with_retry(
    cmd: list[str],
    *,
    cwd: Path,
    max_attempts: int = 4,
    check: bool = True,
) -> Any:
    """Run a git/gh network command with backoff retries on transient network/5xx errors."""
    return run_with_retry(cmd, cwd=cwd, max_attempts=max_attempts, check=check, runner=run, sleeper=time.sleep)


def _is_pr_merged(pr_num: str, cwd: Path) -> bool:
    res = _run_with_retry(
        ["gh", "pr", "view", str(pr_num), "--json", "state"],
        cwd=cwd,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        try:
            return str(json.loads(res.stdout).get("state", "")).upper() == "MERGED"
        except json.JSONDecodeError:
            return False
    return False


def _find_open_pr(branch: str, cwd: Path) -> tuple[str, str]:
    pr_list = _run_with_retry(
        ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,url"],
        cwd=cwd,
        check=False,
    )
    if pr_list.returncode == 0 and pr_list.stdout.strip():
        items = json.loads(pr_list.stdout)
        if items:
            return str(items[0].get("number", "")), str(items[0].get("url", ""))
    return "", ""


def _ensure_bot_identity(repo_root: Path) -> None:
    run(["git", "config", "user.name", BOT_NAME], cwd=repo_root)
    run(["git", "config", "user.email", BOT_EMAIL], cwd=repo_root)


def _extract_pr_number(pr_url: str) -> str:
    m = re.search(r"(\d+)$", pr_url.strip().rstrip("/"))
    if not m:
        raise BumpError(f"Could not extract PR number from URL: {pr_url!r}")
    return m.group(1)


def _existing_or_tracked_paths(repo_root: Path, candidates: list[str]) -> list[str]:
    selected: list[str] = []
    for rel in candidates:
        clean = rel.strip()
        if not clean:
            continue
        if (repo_root / clean).exists():
            selected.append(clean)
            continue
        # Include deleted tracked paths as well
        chk = run(["git", "ls-files", "--", clean], cwd=repo_root, check=False)
        if chk.returncode == 0 and chk.stdout.strip():
            selected.append(clean)
    return selected


def merge_pr(
    cfg: AutomationConfig,
    *,
    pkg: str,
    pr_num: str,
    branch: str,
    pr_url: str = "",
    close_comment: str = "",
    notify_title: str = "",
    run_url: str = "",
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Squash-merge an open PR with rebase retries, then close failure issue and notify."""
    repo_root = cfg.repo_root
    base = cfg.overlay.base_branch
    _ensure_bot_identity(repo_root)

    merged = False
    last_err = ""
    for attempt in range(1, max_attempts + 1):
        res = run(["gh", "pr", "merge", str(pr_num), "--squash", "--delete-branch"], cwd=repo_root, check=False)
        if res.returncode == 0:
            merged = True
            break
        last_err = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
        if _is_pr_merged(str(pr_num), repo_root):
            merged = True
            break
        if attempt < max_attempts:
            time.sleep(attempt * 3)
            _run_with_retry(["git", "fetch", "origin", base], cwd=repo_root)
            rb = run(["git", "rebase", f"origin/{base}"], cwd=repo_root, check=False)
            if rb.returncode != 0:
                rb_err = ((rb.stderr or "") + "\n" + (rb.stdout or "")).strip()
                run(["git", "rebase", "--abort"], cwd=repo_root, check=False)
                raise BumpError(f"Rebase failed while merging PR #{pr_num} for {pkg}:\n{rb_err[-1000:]}")
            _run_with_retry(["git", "push", "--force", "origin", branch], cwd=repo_root)

    if not merged:
        suffix = f"\n{last_err[-1000:]}" if last_err else ""
        raise BumpError(f"Failed to auto-merge PR #{pr_num} for {pkg} after {max_attempts} attempts{suffix}")

    if close_comment:
        close_github_failure_issue(cfg, pkg, close_comment)
    if notify_title:
        notify_event(
            cfg,
            event="merged",
            pkg=pkg,
            title=notify_title,
            pr_url=pr_url,
            run_url=run_url,
        )

    return {
        "status": "merged",
        "pkg": pkg,
        "pr_num": str(pr_num),
        "pr_url": pr_url,
        "branch": branch,
        "base": base,
    }


def publish_pr(
    cfg: AutomationConfig,
    *,
    pkg: str,
    branch: str,
    commit_message: str,
    pr_title: str,
    pr_body: str,
    paths: list[str] | None = None,
    include_extra_paths: bool = False,
    draft: bool = False,
    auto_merge: bool = False,
    keep_pr_metadata: bool = False,
    skip_ci: bool = False,
    close_comment: str = "",
    merge_notify_title: str = "",
    run_url: str = "",
) -> dict[str, Any]:
    """Commit staged changes to a branch, upsert a PR, and optionally auto-merge it."""
    repo_root = cfg.repo_root
    base = cfg.overlay.base_branch
    _ensure_bot_identity(repo_root)

    stage_paths = list(paths) if paths else [pkg]
    if include_extra_paths:
        stage_paths.extend(cfg.ai_repair.allowed_extra_paths)
        if cfg.ai_repair.allow_package_smoke_edit and "/" in pkg:
            stage_paths.append(f".github/smoke/{pkg}.sh")
    existing_paths = _existing_or_tracked_paths(repo_root, stage_paths)
    if not existing_paths:
        return {"status": "no_changes", "pkg": pkg, "branch": branch, "base": base, "pr_num": "", "pr_url": ""}

    run(["git", "checkout", "-B", branch], cwd=repo_root)
    run(["git", "add", "-A", "--", *existing_paths], cwd=repo_root)
    diff_chk = run(["git", "diff", "--cached", "--quiet"], cwd=repo_root, check=False)
    if diff_chk.returncode == 0:
        return {"status": "no_changes", "pkg": pkg, "branch": branch, "base": base, "pr_num": "", "pr_url": ""}

    final_commit_msg = commit_message.rstrip()
    if skip_ci and "[skip ci]" not in final_commit_msg.lower():
        final_commit_msg = f"{final_commit_msg}\n\n[skip ci]"
    run(["git", "commit", "-m", final_commit_msg], cwd=repo_root)

    # Guard against stale queued checkouts: if origin/<base> already merged the exact same
    # changes for the target paths, skip pushing and avoid opening a duplicate PR.
    fetch_base = _run_with_retry(["git", "fetch", "origin", base], cwd=repo_root, check=False)
    if fetch_base.returncode == 0:
        base_ref = f"origin/{base}"
        base_diff = run(["git", "diff", "--quiet", base_ref, "HEAD", "--", *existing_paths], cwd=repo_root, check=False)
        if base_diff.returncode == 0:
            return {"status": "no_changes", "pkg": pkg, "branch": branch, "base": base, "pr_num": "", "pr_url": ""}
        rb = run(["git", "rebase", base_ref], cwd=repo_root, check=False)
        if rb.returncode != 0:
            run(["git", "rebase", "--abort"], cwd=repo_root, check=False)

    _run_with_retry(["git", "push", "--force", "origin", branch], cwd=repo_root)

    pr_num, pr_url = _find_open_pr(branch, repo_root)

    if pr_num:
        if not keep_pr_metadata:
            _run_with_retry(["gh", "pr", "edit", pr_num, "--title", pr_title, "--body", pr_body], cwd=repo_root)
        if not pr_url:
            server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
            repo = os.environ.get("GITHUB_REPOSITORY") or cfg.overlay.repository
            pr_url = f"{server}/{repo}/pull/{pr_num}"
    else:
        cmd = ["gh", "pr", "create", "--base", base, "--head", branch, "--title", pr_title, "--body", pr_body]
        if draft:
            cmd.insert(3, "--draft")
        try:
            created = _run_with_retry(cmd, cwd=repo_root)
            pr_url = created.stdout.strip().splitlines()[-1].strip()
            pr_num = _extract_pr_number(pr_url)
        except BumpError as exc:
            # Recover if an earlier timed-out create actually succeeded on GitHub
            if "already exists" not in str(exc).lower():
                raise
            pr_num, pr_url = _find_open_pr(branch, repo_root)
            if not pr_num:
                raise

    if auto_merge and not draft:
        resolved_comment = close_comment.replace("{pr_num}", pr_num) if close_comment else ""
        return merge_pr(
            cfg,
            pkg=pkg,
            pr_num=pr_num,
            branch=branch,
            pr_url=pr_url,
            close_comment=resolved_comment,
            notify_title=merge_notify_title,
            run_url=run_url,
        )

    return {
        "status": "opened",
        "pkg": pkg,
        "pr_num": pr_num,
        "pr_url": pr_url,
        "branch": branch,
        "base": base,
    }
