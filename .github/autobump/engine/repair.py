"""Pluggable & containerized AI Repair Runner with strict credential and file-scope guardrails.

Primary mode (recommended): runs a static `merry` binary directly inside a Gentoo `stage3`
container (either a committed snapshot of the failed build-test container or a bootstrapped
clean `gentoo/stage3:latest` container) with:
  1. Read-only `/overlay` mount + narrow `:rw` bind-mounts ONLY for `<cat>/<pn>/` and
     `allowed_extra_paths` (`licenses/`).
  2. `--tmpfs /overlay/.git:ro` so `.git/config` credentials never exist inside the container.
  3. Strict `MERRY_*` environment allowlist (zero GitHub / Actions / Telegram / host secrets).
  4. Hard wall-clock timeout (default 7200s / 2h) + post-run git file-scope guardrail.
  5. Independent clean `pkgcheck` + fresh `stage3` verification + Draft PR only (never auto-merge).

Fallback mode: supports any external host CLI via `AI_REPAIR_CMD` / `[ai_repair].command` with
strict environment allowlisting and temporary `.git/config` extraheader stripping.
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


def extract_merry_final_summary(output_text: str, *, max_chars: int = 3500) -> str:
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
        # Porcelain format: XY <path> or XY <old> -> <new>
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
    source_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Unified policy, provider, stage, and anti-waste dedup gate for AI repair."""
    env = source_env if source_env is not None else os.environ
    slug = pkg.replace("/", "-")
    base = {
        "pkg": pkg,
        "slug": slug,
        "should_run": False,
        "use_merry_container": False,
        "max_verify_rounds": cfg.ai_repair.max_verify_rounds,
        "stage3_image": cfg.build.stage3_image,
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
    max_chars: int = 8000,
) -> FailureContext:
    """Update FailureContext with clean-verification failures and current git diff for next repair round."""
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
        "Your Round edits are STILL present on disk under `/overlay`. Fix ONLY the remaining issue(s) below and re-verify.",
    ]
    for label, path in (
        ("clean_pkgcheck", pkgcheck_log),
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
    # Convenience fallback: allow AI_REPAIR_API_KEY when inline MERRY_API_KEY is unset
    if (
        "MERRY_PROVIDER" not in env
        and "MERRY_API_KEY" not in env
        and "MERRY_API_KEY_FILE" not in env
    ):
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
    """Temporarily strip persisted HTTP auth extraheader lines from .git/config while a host agent runs."""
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
    spec = cfg.packages.get(ctx.pkg)
    build_params = describe_build_params(cfg, ctx.pkg, live=ctx.live, python_target=ctx.python_target)
    smoke_path = f"/overlay/{spec.smoke_test_script}" if (spec and spec.smoke_test_script) else ""
    verify_cmd = build_params.get(
        "emerge_cmd",
        f"emerge --verbose --oneshot --usepkg --getbinpkg --usepkg-exclude={ctx.pkg} {ctx.pkg}",
    )
    scene_note = (
        "You are running directly inside a snapshot of the failed Gentoo `stage3` container. "
        "Dependencies are already installed and the failed build tree is preserved under `/var/tmp/portage/`. "
        "Inspect `/var/tmp/portage/*/*/work` and `/var/tmp/portage/*/*/temp/build.log`, fix the package, "
        f"and verify directly inside this container (`{verify_cmd}` or `ebuild` phases)."
        if hot_scene
        else "You are running inside a Gentoo `stage3` container preconfigured with `/var/db/repos/gentoo`, "
        "Gentoo official binhost, cached CI binpkgs, and this package's exact CI Portage settings (`USE`, `FEATURES=test`, `PYTHON_TARGETS`). "
        f"Inspect the failure below, fix the package, and verify directly inside this container (`{verify_cmd}`)."
    )
    if smoke_path and ctx.python_target:
        epython = ctx.python_target.replace("_", ".")
        smoke_step = (
            f"Run the package smoke test (`EPYTHON={epython} bash {smoke_path}`) after installing "
            "to confirm end-to-end integration passes."
        )
    elif smoke_path:
        smoke_step = (
            f"Run the package smoke test (`bash {smoke_path}`) after installing "
            "to confirm end-to-end integration passes."
        )
    else:
        smoke_step = "Verify the installed files/binaries work cleanly after emerging."

    sections = [
        f"# Unattended Autonomous Repair Task: `{ctx.pkg}`"
        + (f" (Verification Feedback Round {ctx.repair_round})" if ctx.repair_round > 1 else ""),
        "",
        "Use the `$gentoo-overlay-repair` skill (`/overlay/.github/autobump/skills/gentoo-overlay-repair/SKILL.md`) for fast triage, decision rules (fix vs already-passing vs external blocker), and Portage verification practices.",
        "",
        "## Execution Mode (CRITICAL)",
        "- **This is a fully unattended, non-interactive CI job.** There is NO human operator to answer questions, approve plans, or run follow-up commands.",
        "- **Do NOT ask questions, do NOT stop after proposing a plan, and do NOT exit early before closing the full fix-and-verify loop.**",
        "- Keep iterating (diagnose -> edit -> build/test -> inspect new error -> fix) until your fix passes verification end-to-end.",
        "- Only exit without a verified fix if you have conclusively proven the issue cannot be solved within the allowed writable paths (e.g., upstream outage or broken dependency outside this overlay); in that case revert any broken edits and explain the exact root cause clearly.",
        "",
        "## Definition of Done (Must Complete Before Exiting)",
        "1. Identify the root cause from the failure logs and container build tree.",
        f"2. Apply the minimal, clean fix strictly within allowed writable paths ({', '.join(allowed)}).",
        "3. If `SRC_URI` or distfiles changed, update the thin `Manifest` (`DIST` entries with `BLAKE2B` + `SHA512`).",
        f"4. Verify the build and tests actually pass inside this container (`{verify_cmd}`).",
        f"5. {smoke_step}",
        "6. Leave the repaired files cleanly on disk under `/overlay` (do NOT run `git commit` or `git push`) and summarize the root cause, fix, and verification commands run.",
        "",
        "## Context",
        f"- **Package**: `{ctx.pkg}`",
        f"- **Failed stage**: `{ctx.stage}`",
        *( [f"- **Target architecture**: `{ctx.arch}`"] if ctx.arch else [] ),
        f"- **Version transition**: `{ctx.local_ver}` -> `{ctx.target_ver}`",
        f"- **Latest ebuild**: `{ctx.ebuild_path or '(unknown)'}`",
        f"- **Allowed writable paths**: {', '.join(allowed)}",
        *( [f"- **Package files**: {', '.join(f'`{f}`' for f in ctx.package_files)}"] if ctx.package_files else [] ),
    ]
    if build_params:
        use_str = " ".join(build_params["use"]) if build_params["use"] else "(default)"
        sections += [
            "",
            "## Exact CI Build & Reproduction Parameters",
            f"- **Target atom**: `{build_params['atom']}`",
            f"- **Build mode**: `{build_params['build_mode']}` (`test={str(build_params['test']).lower()}`, `live={str(build_params['live']).lower()}`)",
            f"- **USE flags**: `{use_str}`",
            *(
                [f"- **PYTHON_TARGET**: `{build_params['python_target']}` (already configured in `/etc/portage/package.use/00-python-target`)"]
                if build_params["python_target"]
                else []
            ),
            f"- **Reproduce / verify command**: `{verify_cmd}`",
        ]
    sections += [
        "",
        "## Environment & Rules",
        f"- {scene_note}",
        "- Follow `AGENTS.md` strictly (unquoted `EAPI=8`, GLEP 76 copyright header, thin Manifest `DIST` entries only, no stray files inside `<category>/<package>/`).",
        "- Only modify files inside the allowed writable paths above. Any out-of-scope edit is automatically reverted after exit.",
        "- An independent clean `pkgcheck` and fresh `stage3` build/smoke test will run after you exit before opening a Draft PR.",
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


def build_merry_docker_cmd(
    cfg: AutomationConfig,
    *,
    pkg: str,
    image: str,
    merry_bin: Path,
    prompt_file: Path,
    entrypoint_file: Path,
    merry_env: Mapping[str, str],
    tree_dir: Path | None = None,
    binpkg_dir: Path | None = None,
    distdir: Path | None = None,
    container_name: str = "",
) -> tuple[list[str], str, dict[str, str]]:
    """Construct the narrow-mount, credential-isolated `docker run` command for Merry."""
    cname = container_name or f"ai-repair-{pkg.replace('/', '-')}-{uuid.uuid4().hex[:8]}"
    repo_root = cfg.repo_root.resolve()
    cmd: list[str] = [
        "docker",
        "run",
        "--rm",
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
    for extra in cfg.ai_repair.allowed_extra_paths:
        rel = extra.strip("/")
        if rel and (repo_root / rel).exists():
            cmd.extend(["-v", f"{repo_root / rel}:/overlay/{rel}:rw"])
    editable_smoke = allowed_package_smoke_path(cfg, pkg)
    if editable_smoke:
        cmd.extend(["-v", f"{repo_root / editable_smoke}:/overlay/{editable_smoke}:rw"])

    cmd.extend(
        [
            "-v",
            f"{merry_bin.resolve()}:/usr/local/bin/merry:ro",
            "-v",
            f"{prompt_file.resolve()}:/repair-prompt.md:ro",
            "-v",
            f"{entrypoint_file.resolve()}:/run-repair.sh:ro",
        ]
    )

    if tree_dir is not None and tree_dir.is_dir():
        tree_mode = "ro" if (tree_dir / "metadata").is_dir() else "rw"
        cmd.extend(["-v", f"{tree_dir.resolve()}:/var/db/repos/gentoo:{tree_mode}"])
    if binpkg_dir is not None and binpkg_dir.is_dir():
        cmd.extend(["-v", f"{binpkg_dir.resolve()}:/var/cache/binpkgs:ro"])
    if distdir is not None and distdir.is_dir():
        cmd.extend(["-v", f"{distdir.resolve()}:/var/cache/distfiles:rw"])

    pass_env = dict(merry_env)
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


def _fix_host_ownership(
    repo_root: Path,
    pkg: str,
    allowed_extra_paths: tuple[str, ...],
    image: str,
    *,
    extra_files: tuple[str, ...] = (),
) -> None:
    if os.geteuid() == 0:
        return
    uid_gid = f"{os.getuid()}:{os.getgid()}"
    targets = [repo_root / pkg]
    for extra in (*allowed_extra_paths, *extra_files):
        rel = extra.strip("/")
        if rel and (repo_root / rel).exists():
            targets.append(repo_root / rel)
    existing = [str(p) for p in targets if p.exists()]
    if not existing:
        return
    res = subprocess.run(["sudo", "-n", "chown", "-R", uid_gid, *existing], check=False, capture_output=True)
    if res.returncode == 0:
        return
    mounts: list[str] = []
    inner: list[str] = []
    for idx, host_path in enumerate(existing):
        mounts.extend(["-v", f"{host_path}:/fix-{idx}"])
        inner.append(f"/fix-{idx}")
    subprocess.run(
        ["docker", "run", "--rm", *mounts, image, "chown", "-R", uid_gid, *inner],
        check=False,
        capture_output=True,
    )


def _revert_workspace(repo_root: Path) -> None:
    run(["git", "checkout", "--", "."], cwd=repo_root, check=False)
    run(["git", "clean", "-fd"], cwd=repo_root, check=False)


def _resolve_repair_temp_parent(trace_file: Path | None) -> str | None:
    """Place container-mounted temp files under RUNNER_TEMP (Docker-out-of-Docker shared volume) when available."""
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


def _run_container_merry(
    cfg: AutomationConfig,
    ctx: FailureContext,
    *,
    tmp_dir: Path,
    prompt_path: Path,
    container_image: str,
    hot_scene: bool,
    merry_bin: Path,
    merry_env: Mapping[str, str],
    tree_dir: Path | None,
    binpkg_dir: Path | None,
    distdir: Path | None,
    trace_file: Path | None,
    timeout: int,
) -> subprocess.CompletedProcess[str] | dict[str, Any]:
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
    docker_cmd, cname, pass_env = build_merry_docker_cmd(
        cfg,
        pkg=ctx.pkg,
        image=container_image,
        merry_bin=merry_bin,
        prompt_file=prompt_path,
        entrypoint_file=entry_path,
        merry_env=merry_env,
        tree_dir=tree_dir,
        binpkg_dir=binpkg_dir,
        distdir=distdir,
    )
    redaction_values = build_redaction_values({**os.environ, **merry_env})
    tail_lines: deque[str] = deque(maxlen=200)
    trace_fh = None
    if trace_file is not None:
        trace_file.parent.mkdir(parents=True, exist_ok=True)
        trace_fh = trace_file.open("w", encoding="utf-8")

    proc: subprocess.Popen[str] | None = None
    timed_out = False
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
            subprocess.run(["docker", "rm", "-f", cname], check=False, capture_output=True)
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
        smoke_rel = allowed_package_smoke_path(cfg, ctx.pkg)
        _fix_host_ownership(
            cfg.repo_root,
            ctx.pkg,
            cfg.ai_repair.allowed_extra_paths,
            container_image,
            extra_files=(smoke_rel,) if smoke_rel else (),
        )

    if timed_out or proc is None:
        _revert_workspace(cfg.repo_root)
        return {
            "status": "timeout",
            "pkg": ctx.pkg,
            **({"trace_file": str(trace_file)} if trace_file else {}),
            "message": f"Containerized Merry repair timed out after {timeout}s; workspace reverted.",
        }

    tail_text = "".join(tail_lines)
    return subprocess.CompletedProcess(docker_cmd, proc.returncode, stdout=tail_text, stderr="")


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
    hot_scene: bool = False,
    merry_bin: Path | None = None,
    tree_dir: Path | None = None,
    binpkg_dir: Path | None = None,
    distdir: Path | None = None,
    trace_file: Path | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    ctx = FailureContext.from_file(context_file)
    if not force and not cfg.ai_repair.enabled:
        return {
            "status": "disabled",
            "pkg": ctx.pkg,
            "message": "Automatic AI repair is disabled ([ai_repair].enabled = false); trigger manually via /ai-fix.",
        }

    eff_timeout = int(timeout_seconds if timeout_seconds is not None else cfg.ai_repair.timeout_seconds)
    cmd_template = (
        command_override
        or os.environ.get("AI_REPAIR_CMD", "").strip()
        or cfg.ai_repair.command.strip()
    )

    temp_parent = _resolve_repair_temp_parent(trace_file)
    with tempfile.TemporaryDirectory(prefix="autobump-ai-repair-", dir=temp_parent) as tmp:
        tmp_dir = Path(tmp)
        prompt_path = tmp_dir / "repair-prompt.md"
        prompt_path.write_text(render_repair_prompt(ctx, cfg, hot_scene=hot_scene), encoding="utf-8")

        if not cmd_template and container_image and merry_bin and merry_bin.is_file():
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
            outcome = _run_container_merry(
                cfg,
                ctx,
                tmp_dir=tmp_dir,
                prompt_path=prompt_path,
                container_image=container_image,
                hot_scene=hot_scene,
                merry_bin=merry_bin,
                merry_env=merry_env,
                tree_dir=tree_dir,
                binpkg_dir=binpkg_dir,
                distdir=distdir,
                trace_file=trace_file,
                timeout=eff_timeout,
            )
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
    summary_meta = {"ai_summary": ai_summary} if ai_summary else {}
    if outcome.returncode != 0:
        detail = (outcome.stderr or outcome.stdout or "").strip()[-2000:]
        return {
            "status": "failed",
            "pkg": ctx.pkg,
            "changed_files": changed,
            **trace_meta,
            **summary_meta,
            "message": f"AI repair exited with {outcome.returncode}:\n{detail}",
        }

    if not changed:
        return {
            "status": "no_changes",
            "pkg": ctx.pkg,
            "changed_files": [],
            **trace_meta,
            **summary_meta,
            "message": "AI repair completed without making file changes.",
        }

    return {
        "status": "patched",
        "pkg": ctx.pkg,
        "changed_files": changed,
        **trace_meta,
        **summary_meta,
        "message": (outcome.stdout or "").strip()[-2000:] or f"AI repair modified {len(changed)} file(s).",
    }
