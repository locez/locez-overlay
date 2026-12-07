"""End-to-end Python orchestrator for the closed-loop AI Repair pipeline.

Replaces ~730 lines of untestable YAML/bash glue with two strictly secret-isolated phases:
  1. `run_repair_pipeline(...)` — runs with ONLY AI/Merry secrets (zero GH_TOKEN/TELEGRAM_*):
     Round 1..N closed loop (Merry -> clean pkgcheck -> clean stage3 -> infra short-circuit
     -> Round N+1 handoff -> per-round candidate patch export -> Step Summary telemetry).
  2. `publish_repair_result(...)` — runs with ONLY GH_TOKEN/TELEGRAM_* (zero MERRY_API_KEY):
     Draft PR publication, Issue/PR decision comments, Telegram alerts, and strict exit policy.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .common import BumpError
from .git_pr import publish_pr
from .notify import format_issue_meta, notify_event
from .repair import enrich_context_with_verification_feedback, run_ai_repair
from .repair_diag import classify_verification_failure, summarize_repair_trace
from .sandbox import GentooSandbox
from .schema import AutomationConfig

RepairFn = Callable[..., dict[str, Any]]
PublishPrFn = Callable[..., dict[str, Any]]
NotifyFn = Callable[..., dict[str, Any]]
CommentFn = Callable[[str, str], None]


def _default_issue_comment(issue_number: str, body: str, repo_root: Path) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(body)
        tmp_path = Path(fh.name)
    try:
        subprocess.run(
            ["gh", "issue", "comment", str(issue_number), "--body-file", str(tmp_path)],
            cwd=str(repo_root),
            check=True,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def run_repair_pipeline(
    cfg: AutomationConfig,
    *,
    pkg: str,
    context_file: Path,
    log_dir: Path,
    sandbox: GentooSandbox,
    use_merry_container: bool = True,
    max_verify_rounds: int | None = None,
    failure_image: str = "",
    live: bool = False,
    python_target: str = "",
    distdir: Path | None = None,
    command_override: str = "",
    merry_version: str = "",
    run_id: str = "local",
    run_attempt: str = "1",
    step_summary_path: Path | None = None,
    repair_fn: RepairFn = run_ai_repair,
) -> dict[str, Any]:
    """Execute the full Round 1..N closed-loop repair + clean verification pipeline (zero GH_TOKEN)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    slug = pkg.replace("/", "-")
    rounds_cap = max(1, int(max_verify_rounds if max_verify_rounds is not None else cfg.ai_repair.max_verify_rounds))
    warm_img = f"ai-repair-r1-warm-{slug}-{run_id}-{run_attempt}" if (use_merry_container and rounds_cap >= 2) else ""
    r1_fail_img = f"ai-repair-r1-fail-{slug}-{run_id}-{run_attempt}" if (use_merry_container and rounds_cap >= 2) else ""

    status = "failed"
    verified = False
    infra_error = False
    infra_reason = ""
    pkgcheck_outcome = "skipped"
    stage3_outcome = "skipped"
    rounds_run = 0
    last_round_result: dict[str, Any] = {}
    patch_files: list[str] = []
    trace_paths: list[Path] = []
    saved_r1_fail_img = ""

    base_image = ""
    prebaked = False
    merry_bin: Path | None = None

    with tempfile.TemporaryDirectory(prefix="ai-pipeline-", dir=str(sandbox.temp_root)) as tmp:
        tmp_dir = Path(tmp)
        try:
            if use_merry_container:
                base_image, prebaked = sandbox.resolve_image(refresh_daily=False)
                try:
                    merry_bin = sandbox.ensure_merry_binary(
                        prebaked=prebaked,
                        requested_version=merry_version,
                        temp_dir=tmp_dir,
                    )
                except (RuntimeError, OSError) as exc:
                    infra_error = True
                    infra_reason = str(exc)
                    status = "failed"
                    last_round_result = {"status": "failed", "message": str(exc)}
                    rounds_cap = 0

            for round_num in range(1, rounds_cap + 1):
                rounds_run = round_num
                trace_path = log_dir / f"ai-trace-round{round_num}.log"
                trace_paths.append(trace_path)
                patch_path = log_dir / f"ai-candidate-round{round_num}.patch"
                round_result_path = tmp_dir / f"ai-result-round{round_num}.json"

                container_image = ""
                hot_scene = False
                round_save_img = ""
                if use_merry_container:
                    if round_num == 1:
                        if failure_image:
                            container_image = failure_image
                            hot_scene = True
                        else:
                            container_image = base_image
                        round_save_img = warm_img
                    else:
                        if saved_r1_fail_img:
                            container_image = saved_r1_fail_img
                            hot_scene = True
                        elif last_round_result.get("saved_image"):
                            container_image = str(last_round_result["saved_image"])
                            hot_scene = True
                        else:
                            container_image = base_image

                try:
                    res = repair_fn(
                        cfg,
                        context_file,
                        command_override=command_override,
                        force=True,
                        container_image=container_image,
                        prebaked=prebaked,
                        hot_scene=hot_scene,
                        merry_bin=merry_bin,
                        sandbox=sandbox,
                        distdir=distdir,
                        save_image=round_save_img,
                        patch_out=patch_path,
                        trace_file=trace_path,
                    )
                except BumpError as exc:
                    res = {"status": "failed", "pkg": pkg, "message": str(exc)}

                last_round_result = res
                round_result_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
                status = str(res.get("status", "failed"))
                if res.get("patch_file"):
                    patch_files.append(Path(str(res["patch_file"])).name)

                if status != "patched":
                    pkgcheck_outcome = "skipped"
                    stage3_outcome = "skipped"
                    break

                # Independent clean pkgcheck inside the unified Gentoo sandbox
                pkgc_log = log_dir / f"round{round_num}-pkgcheck.log"
                pkgc_res = sandbox.run_pkgcheck(pkg, pkgc_log)
                pkgcheck_outcome = "success" if pkgc_res.returncode == 0 else "failure"

                # Independent clean Gentoo stage3 build & smoke test (only if pkgcheck passed)
                round_log_dir = log_dir / f"round{round_num}"
                if pkgc_res.returncode == 0:
                    s3_res = sandbox.run_build_test(
                        mode="build-test",
                        pkg=pkg,
                        live=live,
                        python_target=python_target,
                        log_dir=round_log_dir,
                        distdir=distdir,
                        save_failure_image=r1_fail_img if round_num < rounds_cap else "",
                    )
                    stage3_outcome = "success" if s3_res.returncode == 0 else "failure"
                    if round_num < rounds_cap and s3_res.failure_image:
                        saved_r1_fail_img = s3_res.failure_image
                else:
                    stage3_outcome = "skipped"

                if pkgcheck_outcome == "success" and stage3_outcome == "success":
                    verified = True
                    break

                # Classify clean verification failure — short-circuit CI infra/harness errors immediately
                if pkgc_res.is_infra_error:
                    infra_error = True
                    infra_reason = pkgc_res.reason
                    break

                vclass = classify_verification_failure(
                    pkgcheck_log=pkgc_log,
                    build_log=round_log_dir / "build.log",
                    console_log=round_log_dir / "console.log",
                )
                if vclass["kind"] == "infra":
                    infra_error = True
                    infra_reason = vclass["reason"]
                    break

                if round_num < rounds_cap:
                    enrich_context_with_verification_feedback(
                        context_file,
                        repo_root=cfg.repo_root,
                        round_num=round_num + 1,
                        pkgcheck_outcome=pkgcheck_outcome,
                        stage3_outcome=stage3_outcome,
                        pkgcheck_log=pkgc_log,
                        build_log=round_log_dir / "build.log",
                        console_log=round_log_dir / "console.log",
                        patch_rejects_log=round_log_dir / "patch-rejects.log",
                        prev_result_file=round_result_path,
                    )
        finally:
            sandbox.remove_images(failure_image, warm_img, r1_fail_img)

    summary_md = summarize_repair_trace(
        trace_paths,
        pkg=pkg,
        status=status,
        verified=verified,
        infra_error=infra_error,
    )
    if step_summary_path is not None:
        step_summary_path.parent.mkdir(parents=True, exist_ok=True)
        with step_summary_path.open("a", encoding="utf-8") as fh:
            fh.write(summary_md)

    return {
        "pkg": pkg,
        "slug": slug,
        "arch": sandbox.layout.arch,
        "status": status,
        "verified": verified,
        "rounds": rounds_run,
        "infra_error": infra_error,
        "infra_reason": infra_reason,
        "pkgcheck_outcome": pkgcheck_outcome,
        "stage3_outcome": stage3_outcome,
        "patch_files": patch_files,
        "verdict": last_round_result.get("verdict") or {},
        "ai_summary": str(last_round_result.get("ai_summary") or ""),
        "report_markdown": str(last_round_result.get("report_markdown") or ""),
        "pr_report_markdown": str(last_round_result.get("pr_report_markdown") or ""),
        "message": str(last_round_result.get("message") or ""),
    }


def publish_repair_result(
    cfg: AutomationConfig,
    *,
    pkg: str,
    gate_result: dict[str, Any],
    pipeline_result: dict[str, Any] | None,
    branch: str,
    commit_message: str,
    pr_title: str,
    pr_body: str,
    notify_title: str,
    run_url: str,
    python_target: str = "",
    live: bool = False,
    issue_number: str = "",
    is_pr: bool = False,
    strict: bool = False,
    runner_arch: str = "",
    publish_pr_fn: PublishPrFn = publish_pr,
    notify_fn: NotifyFn = notify_event,
    comment_fn: CommentFn | None = None,
) -> dict[str, Any]:
    """Publish verified Draft PR or post structured diagnosis back to Issue (GH_TOKEN/Telegram only)."""
    slug = pkg.replace("/", "-")
    comment = comment_fn or (lambda num, body: _default_issue_comment(num, body, cfg.repo_root))
    should_run = bool(gate_result.get("should_run"))
    preflight_kind = str(gate_result.get("preflight_kind") or "")
    gate_reason = str(gate_result.get("reason") or "")

    res = pipeline_result or {}
    status = str(res.get("status") or ("disabled" if not should_run else "failed"))
    verified = bool(res.get("verified"))
    rounds = int(res.get("rounds") or 0)
    infra_error = bool(res.get("infra_error"))
    infra_reason = str(res.get("infra_reason") or "")
    pkgc = str(res.get("pkgcheck_outcome") or "skipped")
    s3 = str(res.get("stage3_outcome") or "skipped")
    arch_lc = str(res.get("arch") or runner_arch or os.environ.get("RUNNER_ARCH", "x64")).lower()
    artifact_arch = runner_arch or ("ARM64" if arch_lc == "arm64" else "X64")
    report = str(res.get("report_markdown") or res.get("ai_summary") or "")
    pr_report = str(res.get("pr_report_markdown") or report)
    msg = str(res.get("message") or "")
    patch_files = [str(p) for p in (res.get("patch_files") or [])]

    pr_url = ""
    pr_num = ""

    if verified:
        full_pr_body = pr_body.rstrip() + f"\n\n- Verified on runner arch: `{arch_lc}` (rounds used: `{rounds}`)\n"
        if not is_pr and issue_number and f"Closes #{issue_number}" not in full_pr_body:
            full_pr_body += f"\nCloses #{issue_number}\n"
        if pr_report:
            full_pr_body += f"\n---\n\n{pr_report}\n"
        if not is_pr:
            meta_line = format_issue_meta(
                {"pkg": pkg, "python_target": python_target, "live": live, "arch": arch_lc}
            )
            full_pr_body += f"\n{meta_line}\n"

        pr_res = publish_pr_fn(
            cfg,
            pkg=pkg,
            branch=branch,
            commit_message=commit_message,
            pr_title=pr_title,
            pr_body=full_pr_body,
            draft=True,
            skip_ci=True,
            include_extra_paths=True,
            keep_pr_metadata=is_pr,
            run_url=run_url,
        )
        pr_url = str(pr_res.get("pr_url") or "")
        pr_num = str(pr_res.get("pr_num") or "")

        if pr_url:
            if issue_number:
                hdr = (
                    f"🤖 AI repair updated this PR after passing clean `pkgcheck` + Gentoo `stage3` ({arch_lc}, round {rounds}) verification ({run_url})."
                    if is_pr
                    else f"🤖 AI repair passed clean `pkgcheck` + Gentoo `stage3` ({arch_lc}, round {rounds}) verification and opened Draft PR: {pr_url}"
                )
                body_lines = [hdr]
                if report:
                    body_lines.extend(["", "<details>", "<summary>AI Repair Report</summary>", "", report, "", "</details>"])
                comment(issue_number, "\n".join(body_lines) + "\n")

            notify_fn(
                cfg,
                event="ai_draft_pr",
                pkg=pkg,
                title=notify_title,
                pr_url=pr_url,
                run_url=run_url,
            )

    elif issue_number and (should_run or preflight_kind):
        lines: list[str] = []
        if preflight_kind:
            lines.extend([f"⚡ **AI Repair Pre-flight Triage (`{preflight_kind}`)**", "", gate_reason])
        elif infra_error:
            lines.append(
                f"🚨 **CI Verification Harness Error (Not a Package Defect)** (`pkgcheck={pkgc}`, `stage3={s3}`)"
            )
            if infra_reason:
                lines.extend(["", "```text", infra_reason, "```"])
        elif status == "no_changes":
            lines.append("🤖 **AI Repair Decision: No Changes Applied**")
        elif status == "patched":
            lines.append(
                f"⚠️ **AI Repair Patch Failed Clean Verification after {rounds} round(s)** (`pkgcheck={pkgc}`, `stage3={s3}`)"
            )
        else:
            lines.append(f"⚠️ **AI Repair Did Not Complete** (`status={status}`)")

        if not preflight_kind:
            lines.append("")
            if report:
                lines.append(report)
            elif msg:
                lines.extend(["```text", msg[:2000], "```"])

        lines.extend(["", "---", f"- Workflow run: {run_url}"])
        if patch_files:
            joined = ", ".join(f"`{p}`" for p in patch_files)
            lines.append(
                f"- 💾 Candidate patch(es) preserved ({joined}) in artifact `ai-repair-logs-{slug}-{artifact_arch}`."
            )
        lines.append(
            "- _If you want me to proceed differently (e.g., apply a specific workaround or target another arch), "
            "reply with `/ai-fix [--arch arm64|x64] <your instructions>`._"
        )
        comment(issue_number, "\n".join(lines) + "\n")

    strict_failed = bool(
        strict
        and (
            not should_run
            or status in ("failed", "timeout")
            or (status == "patched" and not verified)
        )
    )
    return {
        "status": status,
        "verified": verified,
        "infra_error": infra_error,
        "pr_url": pr_url,
        "pr_num": pr_num,
        "rounds": rounds,
        "strict_failed": strict_failed,
    }
