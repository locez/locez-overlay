"""Pluggable Notifier: GitHub Issue (with dedup) + Telegram Bot."""

from __future__ import annotations

import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .builder import describe_build_params
from .common import USER_AGENT, run_with_retry
from .schema import AutomationConfig

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ISSUE_META_RE = re.compile(r"<!--\s*autobump-meta:\s*(\{.*?\})\s*-->", re.S)
_RUN_ID_URL_RE = re.compile(r"/actions/runs/([0-9]+)\b")


def format_issue_meta(meta: dict[str, Any]) -> str:
    """Serialize structured machine-readable metadata embedded in a GitHub Issue body."""
    cleaned: dict[str, Any] = {}
    for k, v in sorted(meta.items()):
        if v is None or v == "" or v is False or v == []:
            continue
        cleaned[k] = v
    return f"<!-- autobump-meta: {json.dumps(cleaned, ensure_ascii=False, separators=(',', ':'))} -->"


def parse_issue_meta(body: str, *, title: str = "", label: str = "") -> dict[str, str]:
    """Extract structured issue metadata from `<!-- autobump-meta: {...} -->`."""
    m = _ISSUE_META_RE.search(body or "")
    if m:
        try:
            data = json.loads(m.group(1))
            if isinstance(data, dict):
                out: dict[str, str] = {}
                for k, v in data.items():
                    if v is None:
                        continue
                    if isinstance(v, bool):
                        out[str(k)] = "true" if v else "false"
                    elif isinstance(v, list):
                        out[str(k)] = " ".join(str(x) for x in v)
                    else:
                        out[str(k)] = str(v)
                return out
        except json.JSONDecodeError:
            pass

    parsed: dict[str, str] = {}
    if title:
        # Legacy title format: "[<label>] <cat>/<pn>: <local_ver> -> <target_ver> (<stage> failed)"
        pkg_m = re.match(r"^\[([^\]]+)\]\s+([a-z0-9_-]+/[a-zA-Z0-9_+-]+)(?::|\s|$)", title)
        if pkg_m and (not label or pkg_m.group(1) == label):
            parsed["pkg"] = pkg_m.group(2)
        ver_m = re.search(r"->\s+([^\s(]+)", title)
        if ver_m:
            parsed["target_ver"] = ver_m.group(1)
    return parsed


def fetch_open_failure_issues(cfg: AutomationConfig) -> list[dict[str, str]]:
    """Fetch open failure issues (title + body) for throttling or inspection."""
    repo = cfg.overlay.repository
    label = cfg.notify.github_label
    if not repo or not cfg.notify.github_issue:
        return []
    res = run_with_retry(
        [
            "gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--label",
            label,
            "--limit",
            "100",
            "--json",
            "title,body",
        ],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        items = json.loads(res.stdout)
        return [
            {"title": str(item.get("title", "")), "body": str(item.get("body", ""))}
            for item in items
            if isinstance(item, dict)
        ]
    except json.JSONDecodeError:
        return []


def extract_log_excerpt(log_paths: list[Path], *, max_lines: int = 45, max_chars: int = 3500) -> str:
    """Return a clean, ANSI-stripped tail from the first existing non-empty log file."""
    for path in log_paths:
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            continue
        clean = _ANSI_ESCAPE_RE.sub("", raw)
        lines = clean.splitlines()[-max_lines:]
        excerpt = "\n".join(lines).strip()
        if len(excerpt) > max_chars:
            excerpt = "...(truncated)\n" + excerpt[-(max_chars - 16) :]
        return excerpt
    return ""


def send_telegram(text_html: str) -> bool:
    """Send an HTML message via Telegram Bot API if secrets are configured."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False

    # Telegram message limit is 4096 chars
    if len(text_html) > 3900:
        text_html = text_html[:3850] + "\n...<i>(truncated)</i>"

    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status == 200


def format_telegram_event(
    *,
    overlay_name: str,
    event: str,
    pkg: str,
    title: str,
    detail: str = "",
    url: str = "",
) -> str:
    icons = {
        "failed": "❌",
        "ai_draft_pr": "🤖",
        "zfs_unlocked": "🎉",
        "health_alert": "🩺",
        "merged": "✅",
    }
    icon = icons.get(event, "ℹ️")
    parts = [
        f"{icon} <b>[{html.escape(overlay_name)}] {html.escape(title)}</b>",
        f"Package: <code>{html.escape(pkg)}</code>",
    ]
    if detail:
        snippet = detail.strip()
        if len(snippet) > 1200:
            snippet = snippet[:1200] + "\n...(truncated)"
        parts.append(f"<pre>{html.escape(snippet)}</pre>")
    if url:
        parts.append(f'<a href="{html.escape(url, quote=True)}">Open on GitHub</a>')
    return "\n".join(parts)


def upsert_github_failure_issue(
    cfg: AutomationConfig,
    *,
    pkg: str,
    title: str,
    body: str,
) -> dict[str, Any]:
    """Create or update a deduped GitHub failure issue; returns {'action', 'number', 'url'}."""
    label = cfg.notify.github_label
    repo = cfg.overlay.repository
    run_with_retry(
        [
            "gh",
            "label",
            "create",
            label,
            "-R",
            repo,
            "--color",
            "d93f0b",
            "--description",
            "Automated overlay maintenance failure",
        ],
        check=False,
    )

    search_prefix = f"[{label}] {pkg}"
    res = run_with_retry(
        [
            "gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--label",
            label,
            "--search",
            f"{search_prefix} in:title",
            "--json",
            "number,title,url",
        ],
        check=False,
    )
    existing = None
    if res.returncode == 0 and res.stdout.strip():
        items = json.loads(res.stdout)
        if items:
            existing = items[0]

    if existing:
        num = str(existing["number"])
        if existing.get("title") != title:
            run_with_retry(["gh", "issue", "edit", num, "-R", repo, "--title", title])
            run_with_retry(["gh", "issue", "comment", num, "-R", repo, "--body", body])
            return {"action": "updated", "number": int(num), "url": existing.get("url", "")}
        return {"action": "deduped", "number": int(num), "url": existing.get("url", "")}

    created = run_with_retry(
        ["gh", "issue", "create", "-R", repo, "--title", title, "--label", label, "--body", body]
    )
    url = created.stdout.strip().splitlines()[-1] if created.stdout.strip() else ""
    num = int(url.rstrip("/").split("/")[-1]) if url.rstrip("/").split("/")[-1].isdigit() else 0
    return {"action": "created", "number": num, "url": url}


def close_github_failure_issue(cfg: AutomationConfig, pkg: str, comment: str, *, stage: str = "") -> None:
    label = cfg.notify.github_label
    repo = cfg.overlay.repository
    res = run_with_retry(
        [
            "gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--label",
            label,
            "--search",
            f"[{label}] {pkg} in:title",
            "--json",
            "number,title,body",
        ],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return
    for item in json.loads(res.stdout):
        if stage:
            meta = parse_issue_meta(str(item.get("body", "")), title=str(item.get("title", "")), label=label)
            if meta.get("stage", "") != stage:
                continue
        run_with_retry(["gh", "issue", "close", str(item["number"]), "-R", repo, "--comment", comment], check=False)


def notify_event(
    cfg: AutomationConfig,
    *,
    event: str,
    pkg: str,
    title: str,
    detail: str = "",
    log_excerpt: str = "",
    run_url: str = "",
    pr_url: str = "",
    local_ver: str = "",
    target_ver: str = "",
    stage: str = "",
    arch: str = "",
    python_target: str = "",
    live: bool = False,
) -> dict[str, Any]:
    """Dispatch event to configured channels (GitHub Issue + Telegram)."""
    out: dict[str, Any] = {"event": event, "pkg": pkg, "github": None, "telegram": False}
    mention = f"@{cfg.overlay.maintainer} " if cfg.overlay.maintainer else ""
    link = pr_url or run_url

    if event in ("failed", "zfs_unlocked", "health_alert") and cfg.notify.github_issue:
        build_params = describe_build_params(cfg, pkg, live=live, python_target=python_target)
        gh_title = f"[{cfg.notify.github_label}] {pkg}: {title}"
        gh_body = f"{mention}{title}\n\n"
        if detail:
            gh_body += f"```\n{detail.strip()[:4000]}\n```\n\n"
        if build_params:
            use_sets = build_params.get("use_sets") or []
            if len(use_sets) > 1:
                use_str = " | ".join(" ".join(s) or "(default)" for s in use_sets)
            else:
                use_str = " ".join(build_params["use"]) if build_params["use"] else "(default)"
            mode_flags = f"test={str(build_params['test']).lower()}, live={str(build_params['live']).lower()}"
            if build_params.get("check_kconfig"):
                mode_flags += ", check_kconfig=true"
            param_lines = [
                "### Build Parameters",
                f"- **Atom**: `{build_params['atom']}`",
                f"- **Mode**: `{build_params['build_mode']}` (`{mode_flags}`)",
                f"- **USE**: `{use_str}`",
            ]
            if build_params["python_target"]:
                param_lines.append(f"- **PYTHON_TARGET**: `{build_params['python_target']}`")
            if arch:
                param_lines.append(f"- **Arch**: `{arch}`")
            if build_params["smoke_test_script"]:
                param_lines.append(f"- **Smoke test**: `{build_params['smoke_test_script']}`")
            param_lines.append(f"- **Command**: `{build_params['emerge_cmd']}`")
            gh_body += "\n".join(param_lines) + "\n\n"
        if log_excerpt:
            gh_body += (
                "<details>\n"
                "<summary>Failure log excerpt (tail)</summary>\n\n"
                f"```text\n{log_excerpt.strip()}\n```\n"
                "</details>\n\n"
            )
        if run_url:
            gh_body += f"Workflow run: {run_url}\n"
        if event in ("failed", "health_alert"):
            gh_body += "\n_Comment `/ai-fix` to trigger an AI repair Draft PR attempt._\n"
        run_m = _RUN_ID_URL_RE.search(run_url or "")
        meta: dict[str, Any] = {
            "event": event,
            "pkg": pkg,
            "local_ver": local_ver,
            "target_ver": target_ver,
            "stage": stage,
            "arch": arch,
            "python_target": python_target,
            "live": live or bool(build_params.get("live")),
            "run_id": run_m.group(1) if run_m else "",
            "atom": build_params.get("atom", ""),
            "build_mode": build_params.get("build_mode", ""),
            "use": build_params.get("use", []),
            "test": bool(build_params.get("test")),
        }
        gh_body += f"\n{format_issue_meta(meta)}\n"
        out["github"] = upsert_github_failure_issue(cfg, pkg=pkg, title=gh_title, body=gh_body)
        if out["github"].get("url"):
            link = out["github"]["url"]

    if cfg.notify.telegram and event in cfg.notify.telegram_events:
        # Avoid spamming Telegram if GitHub already deduped an identical open failure
        if not (out["github"] and out["github"].get("action") == "deduped"):
            msg = format_telegram_event(
                overlay_name=cfg.overlay.name,
                event=event,
                pkg=pkg,
                title=title,
                detail=detail,
                url=link,
            )
            try:
                out["telegram"] = send_telegram(msg)
            except (OSError, urllib.error.URLError) as exc:
                out["telegram_error"] = str(exc)

    return out
