"""Guarded AI Repair Runner with strict credential, mount, and file-scope isolation.

Runs static `merry` directly inside a Gentoo container (pre-baked GHCR CI base image,
committed failed build-test hot-scene snapshot, or cold `stage3` fallback) with:
  1. Read-only `/overlay` + narrow `:rw` bind-mounts ONLY for `<cat>/<pn>/`,
     `allowed_extra_paths` (`licenses/`), and optional `.github/smoke/<cat>/<pn>.sh`.
  2. `--tmpfs /overlay/.git:ro` so `.git/config` credentials never exist inside the container.
  3. Strict `MERRY_*` + `CI_*` environment allowlist (zero GitHub / Telegram / host secrets).
  4. Mounted `/usr/local/bin/ci-tool` (`pkgcheck` | `verify` | `verdict`) and `/repair-verdict.json`.
  5. Hard wall-clock timeout + ownership fix + post-run git file-scope guardrail.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .builder import describe_build_params, render_repair_container_entrypoint
from .common import BumpError, run, run_with_retry
from .context import FailureContext
from .repair_diag import (
    CI_TOOL_CONTAINER_PATH,
    VERDICT_CONTAINER_PATH,
    export_candidate_patch,
    format_verdict_markdown,
    parse_repair_verdict,
    preflight_diagnose,
)
from .sandbox import CONTAINER_BUILD_ENV_KEYS, CacheLayout, GentooSandbox, resolve_cache_layout
from .schema import AutomationConfig

MERRY_ENV_KEYS: tuple[str, ...] = (
    "MERRY_MODEL",
    "MERRY_REASONING_EFFORT",
    "MERRY_SERVICE_TIER",
    "MERRY_CONTEXT_WINDOW_TOKENS",
    "MERRY_PROVIDER",
    "MERRY_API_KEY",
    "MERRY_API_KEY_FILE",
    "MERRY_BASE_URL",
    "MERRY_PROVIDER_TYPE",
    "MERRY_PROVIDER_PROTOCOL",
    "MERRY_ANTHROPIC_API_VERSION",
    "MERRY_ANTHROPIC_MAX_OUTPUT_TOKENS",
)

_HOST_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
)

_GIT_EXTRAHEADER_LINE_RE = re.compile(r"^\s*extraheader\s*=.*$", re.I | re.M)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(Bearer\s+|x-api-key\s*:\s*|api[-_]?key\s*[=:]\s*)([^\s\"',;]+)")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TOOL_OR_BOOTSTRAP_LINE_RE = re.compile(
    r"^(?:tool:|tool failed:|model retry\b|>>> | \* |Performing Global Updates|Using single-target |Single-target .* falling back)"
)
_REDACT_VALUE_KEYS: tuple[str, ...] = (
    "MERRY_API_KEY",
    "AI_REPAIR_API_KEY",
    "MERRY_BASE_URL",
    "MERRY_MODEL",
    "MERRY_PROVIDER",
)
_REDACTED = "[REDACTED]"


def build_redaction_values(source_env: Mapping[str, str]) -> tuple[str, ...]:
    """Collect sensitive secret literals (including BASE_URL netloc/hostname) for log redaction."""
    values: set[str] = set()
    for key in _REDACT_VALUE_KEYS:
        val = source_env.get(key, "").strip()
        if len(val) >= 4:
            values.add(val)

    base_url = source_env.get("MERRY_BASE_URL", "").strip()
    if base_url:
        parsed = urlparse(base_url)
        for part in (parsed.netloc, parsed.hostname or ""):
            part = part.strip()
            if len(part) >= 4:
                values.add(part)

    key_file_raw = source_env.get("MERRY_API_KEY_FILE", "").strip()
    if key_file_raw:
        key_file = Path(key_file_raw).expanduser()
        if key_file.is_file():
            try:
                content = key_file.read_text(encoding="utf-8", errors="ignore").strip()
                if len(content) >= 4:
                    values.add(content)
            except OSError:
                pass

    return tuple(sorted(values, key=len, reverse=True))


def redact_sensitive_text(text: str, secret_values: Sequence[str]) -> str:
    """Scrub secret values, base-URL hosts, and auth header tokens from container output."""
    if not text:
        return text
    out = text
    for secret in secret_values:
        if secret and secret in out:
            out = out.replace(secret, _REDACTED)
    return _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)


def extract_merry_final_summary(output_text: str, *, max_chars: int = 8000) -> str:
    """Extract Merry's final assistant message (lines after the last tool/bootstrap progress line)."""
    if not output_text:
        return ""
    clean = _ANSI_ESCAPE_RE.sub("", output_text)
    lines = clean.splitlines()
    last_marker = -1
    for idx, line in enumerate(lines):
        if _TOOL_OR_BOOTSTRAP_LINE_RE.match(line.strip()):
            last_marker = idx
    tail = "\n".join(lines[last_marker + 1 :]).strip()
    if not tail:
        return ""
    if len(tail) > max_chars:
        tail = tail[: max_chars - 20].rstrip() + "\n...(truncated)"
    return tail


def changed_files_in_repo(repo_root: Path) -> list[str]:
    """Return all modified, staged, or untracked relative file paths."""
    res = run(["git", "status", "--porcelain"], cwd=repo_root)
    paths: list[str] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            old_p, new_p = raw.split(" -> ", 1)
            paths.extend([old_p.strip('"'), new_p.strip('"')])
        else:
            paths.append(raw.strip('"'))
    return sorted(set(paths))


def allowed_package_smoke_path(cfg: AutomationConfig, pkg: str) -> str:
    """Return the package's own .github/smoke/<cat>/<pn>.sh if editable and present (never _shared/)."""
    if not cfg.ai_repair.allow_package_smoke_edit or "/" not in pkg:
        return ""
    candidate = f".github/smoke/{pkg}.sh"
    return candidate if (cfg.repo_root / candidate).is_file() else ""


def validate_allowed_changes(
    changed_paths: list[str],
    pkg: str,
    allowed_extra_paths: tuple[str, ...],
    *,
    allowed_exact_files: tuple[str, ...] = (),
) -> list[str]:
    """Return list of disallowed paths (empty list means all changes are within scope)."""
    allowed_prefixes = (f"{pkg.rstrip('/')}/", *(p.rstrip("/") + "/" for p in allowed_extra_paths))
    exact = {p.strip("/") for p in allowed_exact_files if p.strip("/")}
    return [
        p
        for p in changed_paths
        if p.strip("/") not in exact and not any(p.startswith(prefix) for prefix in allowed_prefixes)
    ]


def _has_open_pr(branch: str, repo_root: Path) -> bool:
    if not branch:
        return False
    res = run_with_retry(
        ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return False
    try:
        return bool(json.loads(res.stdout))
    except json.JSONDecodeError:
        return False


def evaluate_repair_gate(
    cfg: AutomationConfig,
    *,
    pkg: str,
    trigger: str = "",
    stage: str = "",
    force: bool = False,
    notify_action: str = "",
    existing_pr_branch: str = "",
    context_file: Path | None = None,
    source_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Unified policy, provider, stage, preflight triage, and anti-waste dedup gate for AI repair."""
    env = source_env if source_env is not None else os.environ
    slug = pkg.replace("/", "-")
    base: dict[str, Any] = {
        "pkg": pkg,
        "slug": slug,
        "should_run": False,
        "use_merry_container": False,
        "max_verify_rounds": cfg.ai_repair.max_verify_rounds,
        "preflight_kind": "",
        "reason": "",
    }

    has_custom = bool(env.get("AI_REPAIR_CMD", "").strip() or cfg.ai_repair.command.strip())
    has_merry = has_merry_provider_config(collect_merry_container_env(env))
    if not has_custom and not has_merry:
        base["reason"] = "Neither Merry provider env (MERRY_MODEL + MERRY_API_KEY) nor AI_REPAIR_CMD is configured."
        return base

    if not force:
        if not cfg.ai_repair.enabled:
            base["reason"] = "Automatic AI repair is disabled ([ai_repair].enabled = false); trigger via /ai-fix."
            return base
        if trigger and trigger not in cfg.ai_repair.auto_triggers:
            base["reason"] = f"Trigger '{trigger}' is not enabled in ai_repair.auto_triggers."
            return base
        if stage and stage not in cfg.ai_repair.repairable_stages:
            base["reason"] = f"Stage '{stage}' is non-repairable (not in ai_repair.repairable_stages)."
            return base
        if notify_action == "deduped":
            base["reason"] = "Skipping automatic AI repair because an identical failure issue is already open (deduped)."
            return base
        if existing_pr_branch and _has_open_pr(existing_pr_branch, cfg.repo_root):
            base["reason"] = f"Skipping automatic AI repair because an open Draft PR already exists on '{existing_pr_branch}'."
            return base
        if context_file is not None and context_file.is_file():
            try:
                preflight = preflight_diagnose(FailureContext.from_file(context_file))
            except (OSError, json.JSONDecodeError, TypeError):
                preflight = None
            if preflight is not None:
                base["preflight_kind"] = preflight["kind"]
                base["reason"] = preflight["reason"]
                return base

    base["should_run"] = True
    base["use_merry_container"] = not has_custom
    base["reason"] = "Eligible for AI repair."
    return base


def enrich_context_with_verification_feedback(
    context_file: Path,
    *,
    repo_root: Path,
    round_num: int,
    pkgcheck_outcome: str,
    stage3_outcome: str,
    pkgcheck_log: Path | None = None,
    build_log: Path | None = None,
    console_log: Path | None = None,
    patch_rejects_log: Path | None = None,
    prev_result_file: Path | None = None,
    max_chars: int = 8000,
) -> FailureContext:
    """Update FailureContext with clean-verification failures, Round N-1 handoff, and current git diff."""
    ctx = FailureContext.from_file(context_file)
    ctx.repair_round = round_num

    diff_targets = [ctx.pkg]
    if ctx.smoke_test_path:
        diff_targets.append(ctx.smoke_test_path)
    diff_res = subprocess.run(
        ["git", "diff", "--", *diff_targets],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
    )
    if diff_res.returncode == 0:
        ctx.git_diff = diff_res.stdout[:8000]

    feedback_parts = [
        f"Your previous patch (Round {round_num - 1}) failed independent clean CI verification "
        f"(`pkgcheck={pkgcheck_outcome}`, `clean_stage3={stage3_outcome}`).",
        "Your Round edits are STILL present on disk under `/overlay`. Fix ONLY the remaining issue(s) below and re-verify (do NOT redo already-passing work from scratch).",
    ]
    if prev_result_file is not None and prev_result_file.is_file():
        try:
            prev_data = json.loads(prev_result_file.read_text(encoding="utf-8", errors="replace"))
            prev_report = format_verdict_markdown(
                prev_data.get("verdict") or {},
                fallback_summary=str(prev_data.get("ai_summary") or ""),
            )
            if prev_report:
                feedback_parts.append(f"\n### Round {round_num - 1} Handoff Summary\n{prev_report[:2500]}")
        except (OSError, json.JSONDecodeError):
            pass

    for label, path in (
        ("clean_pkgcheck", pkgcheck_log),
        ("clean_patch_rejects", patch_rejects_log),
        ("clean_stage3_build", build_log),
        ("clean_stage3_console", console_log),
    ):
        if path is not None and path.is_file():
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                tail = raw[-max_chars:]
                ctx.logs[label] = tail
                feedback_parts.append(f"\n### {label}\n```text\n{tail[-4000:]}\n```")

    ctx.verification_feedback = "\n".join(feedback_parts)
    ctx.write(context_file)
    return ctx


def collect_merry_container_env(source_env: Mapping[str, str]) -> dict[str, str]:
    """Extract ONLY allowlisted MERRY_* provider variables for container injection."""
    env: dict[str, str] = {}
    for key in MERRY_ENV_KEYS:
        val = source_env.get(key, "").strip()
        if val:
            env[key] = val
    if "MERRY_PROVIDER" not in env and "MERRY_API_KEY" not in env and "MERRY_API_KEY_FILE" not in env:
        fallback_key = source_env.get("AI_REPAIR_API_KEY", "").strip()
        if fallback_key:
            env["MERRY_API_KEY"] = fallback_key
    return env


def has_merry_provider_config(merry_env: Mapping[str, str]) -> bool:
    """Return True if either Named mode (MERRY_PROVIDER) or Inline mode (key + model) is configured."""
    if merry_env.get("MERRY_PROVIDER"):
        return True
    has_key = bool(merry_env.get("MERRY_API_KEY") or merry_env.get("MERRY_API_KEY_FILE"))
    return has_key and bool(merry_env.get("MERRY_MODEL"))


def build_isolated_host_env(
    source_env: Mapping[str, str],
    *,
    tmpdir: Path,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a strict-allowlist environment for host-executed custom repair commands."""
    env: dict[str, str] = {key: val for key in _HOST_BASE_ENV_KEYS if (val := source_env.get(key))}
    env["TMPDIR"] = str(tmpdir)
    env.update(collect_merry_container_env(source_env))
    if api_key := source_env.get("AI_REPAIR_API_KEY", "").strip():
        env["AI_REPAIR_API_KEY"] = api_key
    if extra_env:
        env.update(extra_env)
    return env


@contextmanager
def _strip_git_extraheader(repo_root: Path) -> Iterator[None]:
    git_cfg = repo_root / ".git" / "config"
    if not git_cfg.is_file():
        yield
        return
    original = git_cfg.read_text(encoding="utf-8", errors="replace")
    stripped = _GIT_EXTRAHEADER_LINE_RE.sub("", original)
    if stripped == original:
        yield
        return
    git_cfg.write_text(stripped, encoding="utf-8")
    try:
        yield
    finally:
        git_cfg.write_text(original, encoding="utf-8")


def render_repair_prompt(
    ctx: FailureContext,
    cfg: AutomationConfig,
    *,
    hot_scene: bool = False,
) -> str:
    """Render a concise, actionable Markdown repair task prompt from FailureContext."""
    allowed = [f"`{ctx.pkg}/`", *(f"`{p}`" for p in cfg.ai_repair.allowed_extra_paths)]
    editable_smoke = allowed_package_smoke_path(cfg, ctx.pkg)
    if editable_smoke:
        allowed.append(f"`{editable_smoke}`")
    build_params = describe_build_params(cfg, ctx.pkg, live=ctx.live, python_target=ctx.python_target)
    scene_note = (
        "You are running inside a warm snapshot of the failed Gentoo container. "
        "Dependencies are installed and the failed build tree is preserved under `/var/tmp/portage/`."
        if hot_scene
        else "You are running inside a preconfigured Gentoo CI container with `/var/db/repos/gentoo`, "
        "official binhost, cached CI binpkgs/distfiles, and this package's exact CI Portage settings."
    )

    sections = [
        f"# Unattended Autonomous Repair Task: `{ctx.pkg}`"
        + (f" (Verification Feedback Round {ctx.repair_round})" if ctx.repair_round > 1 else ""),
        "",
        "Use the `$gentoo-overlay-repair` skill (`/overlay/.github/autobump/skills/gentoo-overlay-repair/SKILL.md`) for fast triage, decision rules, and Portage verification practices.",
        "",
        "## Execution Mode (CRITICAL)",
        "- **Fully unattended, non-interactive CI job.** Never ask questions or stop after proposing a plan.",
        "- Iterate (diagnose -> edit -> test -> inspect -> fix) until both `ci-tool pkgcheck` and `ci-tool verify` exit 0.",
        "- Only exit without a fix if you conclusively prove the defect is outside allowed writable paths; revert broken edits and record the verdict via `ci-tool verdict`.",
        "",
        "## Built-in Container Verification CLI (`ci-tool`)",
        "- `ci-tool pkgcheck` — runs the exact CI `pkgcheck scan --color n --exit error` check for this package.",
        "- `ci-tool verify` — dynamically re-renders & runs the exact CI build matrix (all `use_sets`, `check_kconfig`, `EPYTHON`, and smoke test) for your on-disk ebuild.",
        "- `ci-tool verdict --outcome <patched|external_blocker|upstream_bug|missing_dep|already_passes|infra_error> --layer <L1|L2|L3|L4> --confidence <high|medium|low> --root-cause \"...\" --change \"...\" --verify \"...\"` — validates & writes `/repair-verdict.json` (used verbatim in the Draft PR body & Issue comment without truncation).",
        "",
        "## Definition of Done",
        "1. Identify root cause from the logs (`patch_rejects`, `portage_build`, `console`) and `/var/tmp/portage/`.",
        f"2. Apply the minimal, clean fix strictly within allowed writable paths ({', '.join(allowed)}).",
        "3. Update thin `Manifest` (`BLAKE2B` + `SHA512`) whenever `SRC_URI` or distfiles change.",
        "4. Run `ci-tool pkgcheck` and `ci-tool verify` and confirm both exit `0`.",
        "5. Leave repaired files cleanly on disk under `/overlay` (never run `git commit` or `git push`) and record your structured verdict via `ci-tool verdict`.",
        "",
        "## Context",
        f"- **Package**: `{ctx.pkg}`",
        f"- **Failed stage**: `{ctx.stage}`",
        *([f"- **Target architecture**: `{ctx.arch}`"] if ctx.arch else []),
        f"- **Version transition**: `{ctx.local_ver}` -> `{ctx.target_ver}`",
        f"- **Latest ebuild**: `{ctx.ebuild_path or '(unknown)'}`",
        f"- **Allowed writable paths**: {', '.join(allowed)}",
        *([f"- **Package files**: {', '.join(f'`{f}`' for f in ctx.package_files)}"] if ctx.package_files else []),
    ]
    if build_params:
        use_sets = build_params.get("use_sets") or []
        use_str = (
            " | ".join(" ".join(s) or "(default)" for s in use_sets)
            if len(use_sets) > 1
            else (" ".join(build_params["use"]) if build_params["use"] else "(default)")
        )
        mode_flags = f"test={str(build_params['test']).lower()}, live={str(build_params['live']).lower()}"
        if build_params.get("check_kconfig"):
            mode_flags += ", check_kconfig=true"
        sections += [
            "",
            "## Exact CI Build & Verification Matrix",
            f"- **Target atom**: `{build_params['atom']}`",
            f"- **Build mode**: `{build_params['build_mode']}` (`{mode_flags}`)",
            f"- **USE matrix**: `{use_str}`",
            *(
                [f"- **PYTHON_TARGET**: `{build_params['python_target']}`"]
                if build_params["python_target"]
                else []
            ),
            "- **Isomorphic verify**: `ci-tool pkgcheck && ci-tool verify`",
        ]
    sections += [
        "",
        "## Environment & Rules",
        f"- {scene_note}",
        "- Follow `AGENTS.md` strictly (unquoted `EAPI=8`, GLEP 76 copyright header, thin Manifest `DIST` entries only, zero stray files inside `<category>/<package>/`).",
        "- Never waste time restoring ephemeral container state outside `/overlay` before exiting.",
        "",
        "## Failure Summary",
        "```text",
        ctx.summary.strip() or "(no summary)",
        "```",
    ]
    if ctx.verification_feedback.strip():
        sections += ["", f"## Clean Verification Feedback (Round {ctx.repair_round})", ctx.verification_feedback.strip()]
    if ctx.issue_comments.strip():
        sections += ["", "## Maintainer Issue Discussion & Hints", ctx.issue_comments.strip()]
    if ctx.ebuild_content.strip():
        sections += ["", f"## Current Ebuild (`{ctx.ebuild_path or ctx.pkg}`)", "```bash", ctx.ebuild_content.strip(), "```"]
    if ctx.metadata_xml.strip():
        sections += ["", f"## Package `metadata.xml` (`{ctx.pkg}/metadata.xml`)", "```xml", ctx.metadata_xml.strip(), "```"]
    if ctx.smoke_test_content.strip():
        sections += ["", f"## Package Smoke Test (`{ctx.smoke_test_path}`)", "```bash", ctx.smoke_test_content.strip(), "```"]
    if ctx.manifest_content.strip():
        sections += ["", f"## Package `Manifest` (`{ctx.pkg}/Manifest`)", "```text", ctx.manifest_content.strip(), "```"]
    if ctx.git_diff.strip():
        sections += ["", "## Current Git Diff", "```diff", ctx.git_diff.strip(), "```"]
    for name, content in ctx.logs.items():
        if content.strip():
            sections += ["", f"## Log: `{name}`", "```text", content.strip(), "```"]
    return "\n".join(sections) + "\n"


def _render_ci_tool_wrapper(pkg: str, *, live: bool = False, python_target: str = "") -> str:
    args = [
        "PYTHONDONTWRITEBYTECODE=1",
        "exec",
        "python3",
        "/overlay/.github/autobump/main.py",
        "--repo",
        "/overlay",
        "ci-tool",
        "--pkg",
        shlex.quote(pkg),
    ]
    if live:
        args.append("--live")
    if python_target:
        args.extend(["--python-target", shlex.quote(python_target)])
    args.append('"$@"')
    return "#!/usr/bin/env bash\nset -euo pipefail\n" + " ".join(args) + "\n"


def build_merry_docker_cmd(
    cfg: AutomationConfig,
    *,
    pkg: str,
    image: str,
    prompt_file: Path,
    entrypoint_file: Path,
    merry_env: Mapping[str, str],
    merry_bin: Path | None = None,
    layout: CacheLayout | None = None,
    prebaked: bool = False,
    distdir: Path | None = None,
    ci_tool_script: Path | None = None,
    verdict_file: Path | None = None,
    docker_env: Mapping[str, str] | None = None,
    keep_container: bool = False,
    container_name: str = "",
) -> tuple[list[str], str, dict[str, str]]:
    """Construct the narrow-mount, credential-isolated `docker run` command for Merry."""
    cname = container_name or f"ai-repair-{pkg.replace('/', '-')}-{uuid.uuid4().hex[:8]}"
    repo_root = cfg.repo_root.resolve()
    cmd: list[str] = ["docker", "run"]
    if not keep_container:
        cmd.append("--rm")
    cmd.extend(
        [
            "-i",
            "--name",
            cname,
            "-v",
            f"{repo_root}:/overlay:ro",
            "--tmpfs",
            "/overlay/.git:ro,size=1m",
            "-v",
            f"{repo_root / pkg}:/overlay/{pkg}:rw",
        ]
    )
    for extra in cfg.ai_repair.allowed_extra_paths:
        rel = extra.strip("/")
        if rel and (repo_root / rel).exists():
            cmd.extend(["-v", f"{repo_root / rel}:/overlay/{rel}:rw"])
    editable_smoke = allowed_package_smoke_path(cfg, pkg)
    if editable_smoke:
        cmd.extend(["-v", f"{repo_root / editable_smoke}:/overlay/{editable_smoke}:rw"])

    if merry_bin is not None and merry_bin.is_file():
        cmd.extend(["-v", f"{merry_bin.resolve()}:/usr/local/bin/merry:ro"])
    cmd.extend(
        [
            "-v",
            f"{prompt_file.resolve()}:/repair-prompt.md:ro",
            "-v",
            f"{entrypoint_file.resolve()}:/run-repair.sh:ro",
        ]
    )
    if ci_tool_script is not None and ci_tool_script.is_file():
        cmd.extend(["-v", f"{ci_tool_script.resolve()}:{CI_TOOL_CONTAINER_PATH}:ro"])
    if verdict_file is not None:
        cmd.extend(["-v", f"{verdict_file.resolve()}:{VERDICT_CONTAINER_PATH}:rw"])

    pass_env = dict(merry_env)
    for k, v in (docker_env or {}).items():
        if k in CONTAINER_BUILD_ENV_KEYS and str(v).strip():
            pass_env[k] = str(v).strip()

    if layout is not None:
        if layout.tree_dir.is_dir():
            tree_mode = "ro" if (layout.tree_dir / "metadata").is_dir() else "rw"
            cmd.extend(["-v", f"{layout.tree_dir.resolve()}:/var/db/repos/gentoo:{tree_mode}"])
        if layout.binpkg_dir.is_dir():
            cmd.extend(["-v", f"{layout.binpkg_dir.resolve()}:/var/cache/binpkgs:ro"])
        if layout.binhost_dir is not None and layout.binhost_dir.is_dir():
            cmd.extend(["-v", f"{layout.binhost_dir.resolve()}:/var/cache/binhost:rw"])
        if layout.distfiles_dir is not None and layout.distfiles_dir.is_dir():
            cmd.extend(["-v", f"{layout.distfiles_dir.resolve()}:/var/cache/distfiles:rw"])
            if distdir is not None and distdir.is_dir():
                cmd.extend(["-v", f"{distdir.resolve()}:/seed-distfiles:ro"])
        elif distdir is not None and distdir.is_dir():
            cmd.extend(["-v", f"{distdir.resolve()}:/var/cache/distfiles:rw"])
        if layout.ccache_dir is not None and layout.ccache_dir.is_dir():
            cmd.extend(["-v", f"{layout.ccache_dir.resolve()}:/var/cache/ccache:rw"])
            pass_env.setdefault("CI_ENABLE_CCACHE", "1")
        if layout.sccache_dir is not None and layout.sccache_dir.is_dir():
            cmd.extend(["-v", f"{layout.sccache_dir.resolve()}:/var/cache/sccache:rw"])
            if not prebaked and layout.sccache_bin is not None and layout.sccache_bin.is_file():
                cmd.extend(["-v", f"{layout.sccache_bin.resolve()}:/usr/local/bin/sccache:ro"])
            pass_env.setdefault("CI_ENABLE_SCCACHE", "1")
        if layout.go_cache_dir is not None and layout.go_cache_dir.is_dir():
            cmd.extend(["-v", f"{layout.go_cache_dir.resolve()}:/var/cache/go-build:rw"])
            pass_env.setdefault("CI_ENABLE_GOCACHE", "1")
    elif distdir is not None and distdir.is_dir():
        cmd.extend(["-v", f"{distdir.resolve()}:/var/cache/distfiles:rw"])

    key_file_raw = pass_env.get("MERRY_API_KEY_FILE", "")
    if key_file_raw:
        host_key = Path(key_file_raw).expanduser()
        if host_key.is_file():
            cmd.extend(["-v", f"{host_key.resolve()}:/run/secrets/merry-api.key:ro"])
            pass_env["MERRY_API_KEY_FILE"] = "/run/secrets/merry-api.key"

    for key in sorted(pass_env):
        cmd.extend(["-e", key])

    cmd.extend(["-w", "/overlay", image, "bash", "/run-repair.sh"])
    return cmd, cname, pass_env


def _revert_workspace(repo_root: Path) -> None:
    run(["git", "checkout", "--", "."], cwd=repo_root, check=False)
    run(["git", "clean", "-fd"], cwd=repo_root, check=False)


def _resolve_repair_temp_parent(trace_file: Path | None) -> str | None:
    runner_temp = os.environ.get("RUNNER_TEMP", "").strip()
    if runner_temp and Path(runner_temp).is_dir():
        return runner_temp
    if trace_file is not None and trace_file.parent.is_dir():
        return str(trace_file.parent)
    return None


def _write_trace(trace_file: Path | None, output: str | bytes | None) -> None:
    if trace_file is None or not output:
        return
    trace_file.parent.mkdir(parents=True, exist_ok=True)
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
    trace_file.write_text(text, encoding="utf-8")


def _ownership_targets(cfg: AutomationConfig, pkg: str) -> list[Path]:
    targets = [cfg.repo_root / pkg]
    smoke_rel = allowed_package_smoke_path(cfg, pkg)
    for rel in (*cfg.ai_repair.allowed_extra_paths, *((smoke_rel,) if smoke_rel else ())):
        clean = rel.strip("/")
        if clean:
            targets.append(cfg.repo_root / clean)
    return targets


def _run_container_merry(
    cfg: AutomationConfig,
    ctx: FailureContext,
    *,
    sandbox: GentooSandbox,
    tmp_dir: Path,
    prompt_path: Path,
    verdict_path: Path,
    container_image: str,
    prebaked: bool,
    hot_scene: bool,
    merry_bin: Path | None,
    merry_env: Mapping[str, str],
    distdir: Path | None,
    save_image: str,
    trace_file: Path | None,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str] | dict[str, Any], bool]:
    entry_path = tmp_dir / "run-repair.sh"
    entry_path.write_text(
        render_repair_container_entrypoint(
            cfg,
            pkg=ctx.pkg,
            hot_scene=hot_scene,
            python_target=ctx.python_target,
            live=ctx.live,
        ),
        encoding="utf-8",
    )
    entry_path.chmod(0o755)

    ci_tool_path: Path | None = None
    if ctx.pkg in cfg.packages:
        ci_tool_path = tmp_dir / "ci-tool"
        ci_tool_path.write_text(
            _render_ci_tool_wrapper(ctx.pkg, live=ctx.live, python_target=ctx.python_target),
            encoding="utf-8",
        )
        ci_tool_path.chmod(0o755)

    # Convert inline MERRY_API_KEY to a read-only bind-mounted secret file so `docker commit`
    # can NEVER snapshot the raw API key into local image Config.Env metadata.
    effective_merry_env = dict(merry_env)
    inline_key = effective_merry_env.pop("MERRY_API_KEY", "").strip()
    if inline_key and not effective_merry_env.get("MERRY_API_KEY_FILE"):
        key_file = tmp_dir / "merry-api.key"
        key_file.write_text(inline_key + "\n", encoding="utf-8")
        key_file.chmod(0o600)
        effective_merry_env["MERRY_API_KEY_FILE"] = str(key_file)

    docker_env = sandbox.layout.build_env(os.environ)
    docker_cmd, cname, pass_env = build_merry_docker_cmd(
        cfg,
        pkg=ctx.pkg,
        image=container_image,
        prompt_file=prompt_path,
        entrypoint_file=entry_path,
        merry_env=effective_merry_env,
        merry_bin=merry_bin,
        layout=sandbox.layout,
        prebaked=prebaked,
        distdir=distdir,
        ci_tool_script=ci_tool_path,
        verdict_file=verdict_path,
        docker_env=docker_env,
        keep_container=bool(save_image),
    )
    redaction_values = build_redaction_values({**os.environ, **merry_env})
    tail_lines: deque[str] = deque(maxlen=250)
    trace_fh = None
    if trace_file is not None:
        trace_file.parent.mkdir(parents=True, exist_ok=True)
        trace_fh = trace_file.open("w", encoding="utf-8")

    proc: subprocess.Popen[str] | None = None
    timed_out = False
    committed_ok = False
    reader_thread: threading.Thread | None = None
    try:
        proc = subprocess.Popen(
            docker_cmd,
            cwd=str(cfg.repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env={**os.environ, **pass_env},
        )

        def _stream_output() -> None:
            assert proc is not None and proc.stdout is not None
            for raw_line in proc.stdout:
                clean = redact_sensitive_text(raw_line, redaction_values)
                sys.stderr.write(clean)
                sys.stderr.flush()
                tail_lines.append(clean)
                if trace_fh is not None:
                    trace_fh.write(clean)
                    trace_fh.flush()

        reader_thread = threading.Thread(target=_stream_output, daemon=True)
        reader_thread.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            sandbox.runner(["docker", "rm", "-f", cname], check=False, capture_output=True)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            if reader_thread is not None:
                reader_thread.join(timeout=15)
            if proc.stdout is not None:
                proc.stdout.close()
    finally:
        if trace_fh is not None:
            trace_fh.close()
        # Fix host ownership FIRST so git status & patch export never hit root-owned subdir permissions.
        sandbox.fix_host_ownership(_ownership_targets(cfg, ctx.pkg), container_image)
        if save_image:
            if not timed_out and proc is not None and proc.returncode == 0 and changed_files_in_repo(cfg.repo_root):
                sandbox.runner(["docker", "rmi", "-f", save_image], check=False, capture_output=True)
                cres = sandbox.runner(["docker", "commit", cname, save_image], check=False, capture_output=True)
                committed_ok = cres.returncode == 0
            sandbox.runner(["docker", "rm", "-f", cname], check=False, capture_output=True)

    if timed_out or proc is None:
        _revert_workspace(cfg.repo_root)
        return (
            {
                "status": "timeout",
                "pkg": ctx.pkg,
                **({"trace_file": str(trace_file)} if trace_file else {}),
                "message": f"Containerized Merry repair timed out after {timeout}s; workspace reverted.",
            },
            False,
        )

    return subprocess.CompletedProcess(docker_cmd, proc.returncode, stdout="".join(tail_lines), stderr=""), committed_ok


def _run_host_command(
    cfg: AutomationConfig,
    ctx: FailureContext,
    *,
    cmd_template: str,
    context_file: Path,
    tmp_dir: Path,
    prompt_path: Path,
    trace_file: Path | None,
    timeout: int,
) -> subprocess.CompletedProcess[str] | dict[str, Any]:
    trace_target = trace_file or (tmp_dir / "ai-trajectory.jsonl")
    formatted = cmd_template.format(
        context_file=shlex.quote(str(context_file.resolve())),
        prompt_file=shlex.quote(str(prompt_path.resolve())),
        pkg=shlex.quote(ctx.pkg),
        repo_root=shlex.quote(str(cfg.repo_root.resolve())),
        trace_file=shlex.quote(str(trace_target.resolve())),
    )
    isolated_env = build_isolated_host_env(
        os.environ,
        tmpdir=tmp_dir,
        extra_env={
            "AUTOBUMP_CONTEXT_FILE": str(context_file.resolve()),
            "AUTOBUMP_PROMPT_FILE": str(prompt_path.resolve()),
            "AUTOBUMP_TRACE_FILE": str(trace_target.resolve()),
            "AUTOBUMP_PKG": ctx.pkg,
            "AUTOBUMP_REPO_ROOT": str(cfg.repo_root.resolve()),
        },
    )
    try:
        with _strip_git_extraheader(cfg.repo_root):
            proc = subprocess.run(
                formatted,
                shell=True,
                cwd=str(cfg.repo_root),
                text=True,
                capture_output=True,
                timeout=timeout,
                env=isolated_env,
            )
    except subprocess.TimeoutExpired:
        _revert_workspace(cfg.repo_root)
        return {
            "status": "timeout",
            "pkg": ctx.pkg,
            **({"trace_file": str(trace_file)} if trace_file else {}),
            "message": f"AI repair command timed out after {timeout}s; workspace reverted.",
        }
    if trace_file is not None and not trace_file.exists():
        _write_trace(trace_file, proc.stdout)
    return proc


def run_ai_repair(
    cfg: AutomationConfig,
    context_file: Path,
    *,
    command_override: str = "",
    force: bool = False,
    container_image: str = "",
    prebaked: bool = False,
    hot_scene: bool = False,
    merry_bin: Path | None = None,
    sandbox: GentooSandbox | None = None,
    distdir: Path | None = None,
    save_image: str = "",
    patch_out: Path | None = None,
    trace_file: Path | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Execute one guarded AI repair round (containerized Merry or custom host CLI)."""
    ctx = FailureContext.from_file(context_file)
    if not force and not cfg.ai_repair.enabled:
        return {
            "status": "disabled",
            "pkg": ctx.pkg,
            "message": "Automatic AI repair is disabled ([ai_repair].enabled = false); trigger manually via /ai-fix.",
        }

    if not force:
        preflight = preflight_diagnose(ctx)
        if preflight is not None:
            return {
                "status": "no_changes",
                "pkg": ctx.pkg,
                "changed_files": [],
                "preflight": preflight,
                "ai_summary": f"**Outcome**: `No changes ({preflight['kind']})`\n\n{preflight['reason']}",
                "message": preflight["reason"],
            }

    eff_timeout = int(timeout_seconds if timeout_seconds is not None else cfg.ai_repair.timeout_seconds)
    cmd_template = (
        command_override
        or os.environ.get("AI_REPAIR_CMD", "").strip()
        or cfg.ai_repair.command.strip()
    )

    temp_parent = _resolve_repair_temp_parent(trace_file)
    verdict: dict[str, Any] = {}
    committed_ok = False
    with tempfile.TemporaryDirectory(prefix="autobump-ai-repair-", dir=temp_parent) as tmp:
        tmp_dir = Path(tmp)
        prompt_path = tmp_dir / "repair-prompt.md"
        prompt_path.write_text(render_repair_prompt(ctx, cfg, hot_scene=hot_scene), encoding="utf-8")
        verdict_path = tmp_dir / "repair-verdict.json"
        verdict_path.write_text("{}\n", encoding="utf-8")
        verdict_path.chmod(0o666)

        if not cmd_template and container_image:
            merry_env = collect_merry_container_env(os.environ)
            if not has_merry_provider_config(merry_env):
                return {
                    "status": "disabled",
                    "pkg": ctx.pkg,
                    "message": (
                        "Merry provider env not configured (set MERRY_PROVIDER, or MERRY_MODEL + "
                        "MERRY_API_KEY / MERRY_API_KEY_FILE)."
                    ),
                }
            eff_sandbox = sandbox or GentooSandbox(cfg, resolve_cache_layout(os.environ, create_dirs=False))
            outcome, committed_ok = _run_container_merry(
                cfg,
                ctx,
                sandbox=eff_sandbox,
                tmp_dir=tmp_dir,
                prompt_path=prompt_path,
                verdict_path=verdict_path,
                container_image=container_image,
                prebaked=prebaked,
                hot_scene=hot_scene,
                merry_bin=merry_bin,
                merry_env=merry_env,
                distdir=distdir,
                save_image=save_image,
                trace_file=trace_file,
                timeout=eff_timeout,
            )
            verdict = parse_repair_verdict(verdict_path)
        elif cmd_template:
            outcome = _run_host_command(
                cfg,
                ctx,
                cmd_template=cmd_template,
                context_file=context_file,
                tmp_dir=tmp_dir,
                prompt_path=prompt_path,
                trace_file=trace_file,
                timeout=eff_timeout,
            )
        else:
            return {
                "status": "disabled",
                "pkg": ctx.pkg,
                "message": "No AI repair runner configured (provide Merry container + env or AI_REPAIR_CMD).",
            }

    if isinstance(outcome, dict):
        return outcome

    changed = changed_files_in_repo(cfg.repo_root)
    smoke_rel = allowed_package_smoke_path(cfg, ctx.pkg)
    disallowed = validate_allowed_changes(
        changed,
        ctx.pkg,
        cfg.ai_repair.allowed_extra_paths,
        allowed_exact_files=(smoke_rel,) if smoke_rel else (),
    )
    if disallowed:
        _revert_workspace(cfg.repo_root)
        raise BumpError(
            f"AI repair violated file-scope guardrail for {ctx.pkg}! "
            f"Disallowed paths modified: {disallowed}. Changes reverted."
        )

    trace_meta = {"trace_file": str(trace_file)} if trace_file else {}
    ai_summary = extract_merry_final_summary(outcome.stdout or "")
    report_md = format_verdict_markdown(verdict, fallback_summary=ai_summary, changed_files=changed)
    pr_report_md = format_verdict_markdown(verdict, fallback_summary=ai_summary, changed_files=changed, for_pr=True)
    extra_meta: dict[str, Any] = {**trace_meta}
    if ai_summary:
        extra_meta["ai_summary"] = ai_summary
    if verdict:
        extra_meta["verdict"] = verdict
    if report_md:
        extra_meta["report_markdown"] = report_md
    if pr_report_md:
        extra_meta["pr_report_markdown"] = pr_report_md

    if outcome.returncode != 0:
        detail = (outcome.stderr or outcome.stdout or "").strip()[-2000:]
        return {
            "status": "failed",
            "pkg": ctx.pkg,
            "changed_files": changed,
            **extra_meta,
            "message": f"AI repair exited with {outcome.returncode}:\n{detail}",
        }

    if not changed:
        return {
            "status": "no_changes",
            "pkg": ctx.pkg,
            "changed_files": [],
            **extra_meta,
            "message": "AI repair completed without making file changes.",
        }

    if patch_out is not None:
        saved_patch = export_candidate_patch(cfg.repo_root, changed, patch_out)
        if saved_patch is not None:
            extra_meta["patch_file"] = str(saved_patch)
    if save_image and committed_ok:
        extra_meta["saved_image"] = save_image

    return {
        "status": "patched",
        "pkg": ctx.pkg,
        "changed_files": changed,
        **extra_meta,
        "message": (outcome.stdout or "").strip()[-2000:] or f"AI repair modified {len(changed)} file(s).",
    }
