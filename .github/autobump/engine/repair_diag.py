"""Deterministic triage, verification classification, structured verdicts, patch export, and trace telemetry."""

from __future__ import annotations

import difflib
import json
import re
import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .context import FailureContext

VERDICT_CONTAINER_PATH = "/repair-verdict.json"
CI_TOOL_CONTAINER_PATH = "/usr/local/bin/ci-tool"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

_TRANSIENT_BUMP_RE = re.compile(
    r"(?i)(HTTP Error (?:429|502|503|504)|TLS handshake timeout|timed out|"
    r"Temporary failure in name resolution|Connection reset by peer|RemoteDisconnected)"
)
_MISSING_DEPS_RE = re.compile(
    r"(?i)(__DEPS_TARBALL_URI__|-deps\.tar\.xz[^\n]*(?:404|Not Found|failed|missing))"
)
_INFRA_VERIFY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pkgcheck_repo_init",
        re.compile(
            r"(?i)repo init failed|has missing masters|repos\.conf:.*(?:undefined|invalid)|"
            r"nonexistent profile directory|failed parsing .*make\.profile"
        ),
    ),
    ("docker_daemon", re.compile(r"(?i)Cannot connect to the Docker daemon|Error response from daemon|toomanyrequests")),
    ("runner_disk", re.compile(r"(?i)No space left on device")),
    ("gentoo_sync_infra", re.compile(r"(?i)emerge-webrsync.*failed|Failed to pull image")),
)
_VALID_VERDICT_OUTCOMES: frozenset[str] = frozenset(
    {"patched", "external_blocker", "upstream_bug", "missing_dep", "already_passes", "infra_error"}
)
_TOOL_LINE_RE = re.compile(r"^tool:\s+([a-zA-Z0-9_-]+)\s*(.*)$")


def preflight_diagnose(ctx: FailureContext) -> dict[str, str] | None:
    """Fast zero-LLM deterministic pre-flight triage for automatic triggers."""
    blob = "\n".join([ctx.summary, *ctx.logs.values()])
    if ctx.stage == "bump" and _TRANSIENT_BUMP_RE.search(blob):
        return {
            "kind": "transient_network",
            "reason": (
                "Bump failed due to a transient upstream network/rate-limit error; "
                "skipping automatic AI repair (will retry on next scheduled run or via manual `/ai-fix`)."
            ),
        }
    if _MISSING_DEPS_RE.search(blob):
        return {
            "kind": "missing_deps_tarball",
            "reason": (
                "Offline Go/Rust/Zig dependency tarball (`*-deps.tar.xz`) is missing or uses "
                "`__DEPS_TARBALL_URI__`; regenerate/upload via `/build-deps` or `main.py build-deps --upload`."
            ),
        }
    return None


def classify_verification_failure(
    *,
    pkgcheck_log: Path | None = None,
    build_log: Path | None = None,
    console_log: Path | None = None,
) -> dict[str, str]:
    """Distinguish CI verification harness/infra failures from genuine package QA/build defects."""
    for label, path in (
        ("pkgcheck", pkgcheck_log),
        ("stage3_build", build_log),
        ("stage3_console", console_log),
    ):
        if path is None or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for code, pattern in _INFRA_VERIFY_PATTERNS:
            m = pattern.search(text)
            if m:
                first_line = next(
                    (ln.strip() for ln in text.splitlines() if pattern.search(ln)),
                    m.group(0),
                )
                return {
                    "kind": "infra",
                    "source": label,
                    "code": code,
                    "reason": first_line[:400],
                }
    return {"kind": "package", "source": "", "code": "", "reason": ""}


def parse_repair_verdict(path: Path) -> dict[str, Any]:
    """Safely load and normalize Merry's structured `/repair-verdict.json` output."""
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}

    def _str_list(val: Any) -> list[str]:
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()][:12]
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        return []

    outcome = str(data.get("outcome", "")).strip().lower()
    if outcome not in _VALID_VERDICT_OUTCOMES:
        outcome = ""
    verdict: dict[str, Any] = {}
    if outcome:
        verdict["outcome"] = outcome
    for key in ("layer", "root_cause", "confidence"):
        val = str(data.get(key, "")).strip()
        if val:
            verdict[key] = val[:1500]
    for key in ("changes", "verification", "risks", "maintainer_options"):
        items = _str_list(data.get(key))
        if items:
            verdict[key] = items
    return verdict


def format_verdict_markdown(
    verdict: Mapping[str, Any],
    *,
    fallback_summary: str = "",
    changed_files: Sequence[str] = (),
    for_pr: bool = False,
) -> str:
    """Render a scannable, non-truncated Markdown repair report for Draft PR bodies or Issue comments."""
    lines: list[str] = []
    if verdict:
        hdr_parts = []
        if verdict.get("outcome"):
            hdr_parts.append(f"**Outcome**: `{verdict['outcome']}`")
        if verdict.get("layer"):
            hdr_parts.append(f"**Layer**: `{verdict['layer']}`")
        if verdict.get("confidence"):
            hdr_parts.append(f"**Confidence**: `{verdict['confidence']}`")
        if hdr_parts:
            lines.append(" · ".join(hdr_parts))
        if verdict.get("root_cause"):
            lines.extend(["", "### Root Cause", str(verdict["root_cause"])])
        if verdict.get("changes"):
            lines.extend(["", "### Changes Applied", *(f"- {c}" for c in verdict["changes"])])
        if verdict.get("verification"):
            lines.extend(["", "### Verification Run", *(f"- {v}" for v in verdict["verification"])])
        if verdict.get("risks"):
            lines.extend(["", "### Review Focus & Risks", *(f"- ⚠️ {r}" for r in verdict["risks"])])
        if verdict.get("maintainer_options") and not for_pr:
            lines.extend(["", "### Maintainer Options", *(f"- {opt}" for opt in verdict["maintainer_options"])])

    if for_pr and changed_files:
        review_flags: list[str] = []
        if any("/files/" in p for p in changed_files):
            review_flags.append("Adds/modifies local patch or asset under `files/` — review upstream status & removal condition.")
        if any(p.startswith(".github/smoke/") for p in changed_files):
            review_flags.append("Modifies package smoke test under `.github/smoke/` — verify assertions were not weakened.")
        if any(p.startswith("licenses/") for p in changed_files):
            review_flags.append("Adds/modifies custom license file under `licenses/`.")
        if review_flags:
            lines.extend(["", "### Automated Review Checklist", *(f"- 🔍 {f}" for f in review_flags)])
        lines.extend(["", "### Modified Files", *(f"- `{p}`" for p in changed_files)])

    if lines:
        return "\n".join(lines).strip()

    text = (fallback_summary or "").strip()
    if not text:
        return ""
    if len(text) > 3200 and not for_pr:
        return (
            f"{text[:1600].rstrip()}\n\n"
            "<details>\n<summary>Full AI Repair Report</summary>\n\n"
            f"{text}\n\n</details>"
        )
    return text


def export_candidate_patch(
    repo_root: Path,
    changed_files: Sequence[str],
    out_path: Path,
) -> Path | None:
    """Export a unified diff (tracked edits + untracked new files) so AI work is never lost."""
    if not changed_files:
        return None
    chunks: list[str] = []
    tracked_res = subprocess.run(
        ["git", "diff", "HEAD", "--", *changed_files],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=False,
    )
    if tracked_res.returncode == 0 and tracked_res.stdout.strip():
        chunks.append(tracked_res.stdout.rstrip("\n"))

    untracked_res = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", *changed_files],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=False,
    )
    if untracked_res.returncode == 0:
        for rel in sorted(ln.strip() for ln in untracked_res.stdout.splitlines() if ln.strip()):
            fp = repo_root / rel
            if not fp.is_file():
                continue
            try:
                content = fp.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            except OSError:
                continue
            diff_lines = list(
                difflib.unified_diff(
                    [],
                    content,
                    fromfile="/dev/null",
                    tofile=f"b/{rel}",
                )
            )
            if diff_lines:
                header = f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n"
                chunks.append(header + "".join(diff_lines).rstrip("\n"))

    if not chunks:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(chunks) + "\n", encoding="utf-8")
    return out_path


def _categorize_tool_call(tool_name: str, arg_preview: str) -> str:
    if tool_name in ("read_file", "apply_patch", "write_file", "edit_file"):
        return tool_name
    if tool_name == "run_process":
        low = arg_preview.lower()
        for label, needle in (
            ("emerge", "emerge "),
            ("ebuild", "ebuild "),
            ("pkgcheck", "pkgcheck "),
            ("download", "curl "),
            ("download", "wget "),
            ("patch/tar", "patch "),
            ("patch/tar", "tar "),
            ("kconfig/make", "make "),
            ("smoke", ".github/smoke/"),
        ):
            if needle in low:
                return label
        return "shell_other"
    return tool_name


def summarize_repair_trace(
    trace_paths: Sequence[Path],
    *,
    pkg: str = "",
    status: str = "",
    verified: bool = False,
    infra_error: bool = False,
) -> str:
    """Parse Merry trace logs into a compact Markdown telemetry table for GitHub Step Summary."""
    rows: list[str] = []
    for idx, tp in enumerate(trace_paths, 1):
        if not tp.is_file():
            continue
        tool_calls = 0
        tool_failures = 0
        cats: Counter[str] = Counter()
        for raw in tp.read_text(encoding="utf-8", errors="replace").splitlines():
            s = _ANSI_RE.sub("", raw).strip()
            if s.startswith("tool failed:"):
                tool_failures += 1
            elif m := _TOOL_LINE_RE.match(s):
                tool_calls += 1
                cats[_categorize_tool_call(m.group(1), m.group(2))] += 1
        top = ", ".join(f"{k}:{v}" for k, v in cats.most_common(5)) or "-"
        size_kb = max(1, tp.stat().st_size // 1024)
        rows.append(f"| Round {idx} | {tool_calls} | {tool_failures} | {size_kb} KiB | `{top}` |")

    badge = "🚨 Infra Error" if infra_error else ("✅ Verified" if verified else f"⚠️ `{status or 'unverified'}`")
    lines = [
        f"### 🤖 AI Repair Telemetry — `{pkg or 'package'}` ({badge})",
        "",
    ]
    if rows:
        lines.extend(
            [
                "| Round | Tool Calls | Tool Failures | Trace Size | Top Actions |",
                "|---|---:|---:|---:|---|",
                *rows,
            ]
        )
    else:
        lines.append("_No Merry execution trace captured._")
    return "\n".join(lines) + "\n"
