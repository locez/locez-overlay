"""Idiomatic argparse CLI for the generic Gentoo overlay automation engine."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .builder import (
    render_container_test_script,
    render_health_check_script,
    render_pkgcheck_script,
    resolve_target_atom,
)
from .cache import CachePrunePolicy, prune_local_cache
from .common import detect_ebuild_arches, get_local_version
from .context import (
    FailureContext,
    collect_failure_context,
    extract_issue_failure_info,
    format_trusted_issue_comments,
)
from .deps import DepsOptions, build_deps_for_package, resolve_packages_deps
from .detect import detect_updates
from .git_pr import merge_pr, publish_pr
from .notify import close_github_failure_issue, extract_log_excerpt, notify_event, parse_issue_meta
from .pipeline import publish_repair_result, run_repair_pipeline
from .plugins import bump_package
from .python_compat import apply_python_compat_sync, scan_python_compat_updates
from .repair import evaluate_repair_gate, run_ai_repair
from .repair_diag import VERDICT_CONTAINER_PATH, _VALID_VERDICT_OUTCOMES
from .sandbox import GentooSandbox, resolve_cache_layout
from .schema import AutomationConfig, load_config


def _emit(payload: Any, result_file: str | None = None) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if result_file:
        Path(result_file).write_text(text + "\n", encoding="utf-8")
    print(text)


def _cmd_config_info(cfg: AutomationConfig, _args: argparse.Namespace) -> int:
    _emit(
        {
            "overlay": asdict(cfg.overlay),
            "detect": asdict(cfg.detect),
            "build": asdict(cfg.build),
            "notify": asdict(cfg.notify),
            "ai_repair": asdict(cfg.ai_repair),
            "package_count": len(cfg.packages),
        }
    )
    return 0


def _cmd_detect(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    _emit(
        detect_updates(
            cfg,
            only_pkg=args.only,
            throttle_failed=args.throttle_failed,
            skip_weekly=args.skip_weekly,
            cooldown_state_file=Path(args.cooldown_state) if args.cooldown_state else None,
            cooldown_backup_file=Path(args.cooldown_backup) if args.cooldown_backup else None,
            ignore_cooldown=args.ignore_cooldown,
        ),
        args.result_file,
    )
    return 0


def _cmd_bump(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    distdir = Path(args.distdir) if args.distdir else None
    if args.pkg:
        target = args.target
        if not target:
            det = detect_updates(cfg, only_pkg=args.pkg)
            if det["updates"]:
                target = det["updates"][0]["upstream_ver"]
            else:
                spec = cfg.get_package(args.pkg)
                cur = get_local_version(cfg.repo_root, args.pkg, spec.strategy) or "unknown"
                _emit(
                    {
                        "pkg": args.pkg,
                        "slug": spec.slug,
                        "strategy": spec.strategy,
                        "local_ver": cur,
                        "target_ver": cur,
                        "policy": spec.policy,
                        "status": "skipped",
                        "message": f"{args.pkg} is already up-to-date",
                    },
                    args.result_file,
                )
                return 0
        res = bump_package(cfg, args.pkg, target, upload_vendor=args.upload_vendor, distdir=distdir)
        _emit(res, args.result_file)
        return 1 if res["status"] == "failed" else 0

    det = detect_updates(cfg)
    results = []
    any_failed = bool(det["errors"])
    for item in det["updates"]:
        r = bump_package(cfg, item["pkg"], item["upstream_ver"], upload_vendor=args.upload_vendor, distdir=distdir)
        results.append(r)
        if r["status"] == "failed":
            any_failed = True
    _emit({"results": results, "detect_errors": det["errors"], "zfs_alerts": det["zfs_alerts"]}, args.result_file)
    return 1 if any_failed else 0


def _cmd_render_build_script(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    spec = cfg.get_package(args.pkg)
    atom = resolve_target_atom(cfg, args.pkg, live=args.live)
    script = render_container_test_script(
        cfg,
        spec,
        atom=atom,
        overlay_mount=args.overlay_mount,
        log_dir=args.log_dir,
        python_target=args.python_target,
        verify_only=args.verify_only,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(script, encoding="utf-8")
    out_path.chmod(0o755)
    _emit({"pkg": args.pkg, "atom": atom, "mode": spec.build.mode, "script": str(out_path)})
    return 0


def _cmd_ci_cache_keys(_cfg: AutomationConfig, args: argparse.Namespace) -> int:
    layout = resolve_cache_layout(
        os.environ,
        tree_dir=Path(args.tree_dir) if args.tree_dir else None,
        binpkg_dir=Path(args.binpkg_dir) if args.binpkg_dir else None,
    )
    keys = layout.to_cache_keys(
        pkg=args.pkg,
        python_target=args.python_target,
        run_id=os.environ.get("GITHUB_RUN_ID", ""),
        run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", ""),
    )
    _emit(keys, args.result_file)
    return 0


def _cmd_ci_build(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    layout = resolve_cache_layout(
        os.environ,
        tree_dir=Path(args.tree_dir) if args.tree_dir else None,
        binpkg_dir=Path(args.binpkg_dir) if args.binpkg_dir else None,
    )
    sandbox = GentooSandbox(cfg, layout)
    res = sandbox.run_build_test(
        mode=args.mode,
        pkg=args.pkg,
        live=args.live,
        python_target=args.python_target,
        log_dir=Path(args.log_dir),
        distdir=Path(args.distdir) if args.distdir else None,
        save_failure_image=args.save_failure_image,
        timeout_seconds=int(args.timeout_minutes) * 60,
        tree_cache_hit=args.tree_cache_hit,
    )
    _emit(res.to_dict(), args.result_file)
    return res.returncode


def _cmd_ci_repair_run(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    layout = resolve_cache_layout(
        os.environ,
        tree_dir=Path(args.tree_dir) if args.tree_dir else None,
        binpkg_dir=Path(args.binpkg_dir) if args.binpkg_dir else None,
    )
    sandbox = GentooSandbox(cfg, layout)
    step_summary = Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None
    res = run_repair_pipeline(
        cfg,
        pkg=args.pkg,
        context_file=Path(args.context),
        log_dir=Path(args.log_dir),
        sandbox=sandbox,
        use_merry_container=args.use_merry_container,
        max_verify_rounds=args.max_verify_rounds,
        failure_image=args.failure_image,
        live=args.live,
        python_target=args.python_target,
        distdir=Path(args.distdir) if args.distdir else None,
        command_override=args.command,
        merry_version=args.merry_version,
        run_id=os.environ.get("GITHUB_RUN_ID", "local"),
        run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        step_summary_path=step_summary,
    )
    _emit(res, args.result_file)
    return 0


def _cmd_ci_repair_publish(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    gate_data = json.loads(Path(args.gate_file).read_text(encoding="utf-8")) if args.gate_file and Path(args.gate_file).is_file() else {}
    pipe_data = json.loads(Path(args.pipeline_file).read_text(encoding="utf-8")) if args.pipeline_file and Path(args.pipeline_file).is_file() else None
    pr_body = args.pr_body
    if args.pr_body_file and Path(args.pr_body_file).is_file():
        pr_body = Path(args.pr_body_file).read_text(encoding="utf-8", errors="replace")
    elif not pr_body and os.environ.get("PR_BODY"):
        pr_body = os.environ["PR_BODY"]

    res = publish_repair_result(
        cfg,
        pkg=args.pkg,
        gate_result=gate_data,
        pipeline_result=pipe_data,
        branch=args.branch,
        commit_message=args.commit_message,
        pr_title=args.pr_title,
        pr_body=pr_body,
        notify_title=args.notify_title,
        run_url=args.run_url,
        python_target=args.python_target,
        live=args.live,
        issue_number=args.issue_number,
        is_pr=args.is_pr,
        strict=args.strict,
        runner_arch=os.environ.get("RUNNER_ARCH", ""),
    )
    _emit(res, args.result_file)
    return 1 if res.get("strict_failed") else 0


def _cmd_ci_tool(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    action = args.tool_action
    if action == "pkgcheck":
        if shutil.which("pkgcheck"):
            proc = subprocess.run(
                ["pkgcheck", "scan", "--color", "n", "--exit", "error", args.pkg],
                cwd=str(cfg.repo_root),
                check=False,
            )
            return proc.returncode
        # Cold stage3 fallback (prebaked=False): bootstrap repos.conf + install pkgcheck via binhost
        script = render_pkgcheck_script(cfg, args.pkg, overlay_mount=str(cfg.repo_root))
        out = Path("/tmp/ci-pkgcheck-resolved.sh")
        out.write_text(script, encoding="utf-8")
        out.chmod(0o755)
        proc = subprocess.run(["bash", str(out)], check=False)
        return proc.returncode

    if action == "verify":
        spec = cfg.get_package(args.pkg)
        atom = resolve_target_atom(cfg, args.pkg, live=args.live)
        script = render_container_test_script(
            cfg,
            spec,
            atom=atom,
            overlay_mount=str(cfg.repo_root),
            log_dir="/tmp/ci-verify-logs",
            python_target=args.python_target,
            verify_only=True,
        )
        out = Path("/tmp/ci-verify-resolved.sh")
        out.write_text(script, encoding="utf-8")
        out.chmod(0o755)
        proc = subprocess.run(["bash", str(out)], check=False)
        return proc.returncode

    if action == "verdict":
        outcome = args.outcome.strip().lower()
        if outcome not in _VALID_VERDICT_OUTCOMES:
            print(f"Invalid --outcome '{outcome}'; expected one of {sorted(_VALID_VERDICT_OUTCOMES)}", file=sys.stderr)
            return 2
        payload: dict[str, Any] = {"outcome": outcome}
        if args.layer:
            payload["layer"] = args.layer.strip()
        if args.confidence:
            payload["confidence"] = args.confidence.strip()
        if args.root_cause:
            payload["root_cause"] = args.root_cause.strip()
        if args.change:
            payload["changes"] = [c.strip() for c in args.change if c.strip()]
        if args.verify:
            payload["verification"] = [v.strip() for v in args.verify if v.strip()]
        if args.risk:
            payload["risks"] = [r.strip() for r in args.risk if r.strip()]
        if args.option:
            payload["maintainer_options"] = [o.strip() for o in args.option if o.strip()]
        out_path = Path(args.out or VERDICT_CONTAINER_PATH)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote validated verdict to {out_path}")
        return 0

    return 2


def _cmd_render_health_script(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    script = render_health_check_script(
        cfg,
        overlay_mount=args.overlay_mount,
        log_dir=args.log_dir,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(script, encoding="utf-8")
    out_path.chmod(0o755)
    _emit({"packages": len(cfg.packages), "script": str(out_path)})
    return 0


def _cmd_prune_cache(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    policy = CachePrunePolicy(
        binpkgs_max_gb=args.binpkgs_max_gb,
        binpkgs_target_gb=args.binpkgs_target_gb,
        dead_binpkg_grace_days=args.dead_binpkg_grace_days,
        distfiles_max_gb=args.distfiles_max_gb,
        distfiles_target_gb=args.distfiles_target_gb,
        distfiles_max_age_days=args.distfiles_max_age_days,
        git_max_age_days=args.git_max_age_days,
        go_cache_max_gb=args.go_cache_max_gb,
        go_cache_target_gb=args.go_cache_target_gb,
    )
    res = prune_local_cache(Path(args.cache_root), overlay_root=cfg.repo_root, policy=policy)
    _emit(res, args.result_file)
    return 0


def _cmd_python_compat_detect(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    _emit(scan_python_compat_updates(cfg, only_pkg=args.only), args.result_file)
    return 0


def _cmd_python_compat_sync(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    res = apply_python_compat_sync(cfg, args.pkg)
    _emit(res, args.result_file)
    return 0


def detect_toml_changed_packages(old_toml_text: str, new_toml_text: str) -> set[str]:
    """Return package atoms whose [packages."cat/pn"] table was added or modified."""
    old_pkgs = tomllib.loads(old_toml_text).get("packages", {}) if old_toml_text.strip() else {}
    new_pkgs = tomllib.loads(new_toml_text).get("packages", {}) if new_toml_text.strip() else {}
    changed: set[str] = set()
    for pkg, new_data in new_pkgs.items():
        if old_pkgs.get(pkg) != new_data:
            changed.add(pkg)
    return changed


def detect_shared_smoke_dependents(repo_root: Path, shared_helpers: set[str]) -> set[str]:
    """Return package atoms whose .github/smoke/<cat>/<pn>.sh references any changed _shared helper."""
    if not shared_helpers:
        return set()
    smoke_root = repo_root / ".github" / "smoke"
    if not smoke_root.is_dir():
        return set()
    dependents: set[str] = set()
    for script in smoke_root.glob("*/*.sh"):
        cat = script.parent.name
        if cat.startswith("_"):
            continue
        text = script.read_text(encoding="utf-8", errors="replace")
        if any(helper in text for helper in shared_helpers):
            dependents.add(f"{cat}/{script.stem}")
    return dependents


def _git_changed_packages(repo_root: Path, base: str, *, only_configured: set[str] | None = None) -> list[str]:
    res = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=True,
    )
    found: set[str] = set()
    toml_changed = False
    shared_smoke_changed: set[str] = set()
    for line in res.stdout.splitlines():
        rel = line.strip()
        if not rel:
            continue
        if rel == "metadata/autobump.toml":
            toml_changed = True
            continue
        parts = rel.split("/")
        # Map .github/smoke/_shared/<helper> -> dependent packages
        if len(parts) >= 4 and parts[0] == ".github" and parts[1] == "smoke" and parts[2] == "_shared":
            shared_smoke_changed.add(parts[-1])
            continue
        # Map .github/smoke/<cat>/<pn>.sh -> <cat>/<pn>
        if len(parts) == 4 and parts[0] == ".github" and parts[1] == "smoke" and parts[3].endswith(".sh"):
            candidate = f"{parts[2]}/{parts[3][:-3]}"
            if only_configured is None or candidate in only_configured:
                found.add(candidate)
            continue
        if len(parts) < 3:
            continue
        candidate = f"{parts[0]}/{parts[1]}"
        if only_configured is not None:
            if candidate in only_configured:
                found.add(candidate)
        elif (repo_root / parts[0] / parts[1]).is_dir():
            found.add(candidate)

    for pkg in detect_shared_smoke_dependents(repo_root, shared_smoke_changed):
        if only_configured is None or pkg in only_configured:
            found.add(pkg)

    if toml_changed and (repo_root / "metadata" / "autobump.toml").is_file():
        old_proc = subprocess.run(
            ["git", "show", f"{base}:metadata/autobump.toml"],
            cwd=str(repo_root),
            text=True,
            capture_output=True,
            check=False,
        )
        old_text = old_proc.stdout if old_proc.returncode == 0 else ""
        new_text = (repo_root / "metadata" / "autobump.toml").read_text(encoding="utf-8")
        try:
            for pkg in detect_toml_changed_packages(old_text, new_text):
                if only_configured is None or pkg in only_configured:
                    found.add(pkg)
        except tomllib.TOMLDecodeError:
            pass
    return sorted(found)


def resolve_package_arches(cfg: AutomationConfig, pkg: str, *, live: bool = False) -> list[str]:
    """Determine supported CI architectures ('x64', 'arm64') for a package from build.arches or KEYWORDS."""
    spec = cfg.packages.get(pkg)
    return detect_ebuild_arches(
        cfg.repo_root,
        pkg,
        configured_arches=spec.build.arches if spec else (),
        live=live,
    )


def _cmd_changed_packages(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    pkgs = _git_changed_packages(cfg.repo_root, args.base, only_configured=set(cfg.packages))
    _emit([{"pkg": p, "slug": cfg.packages[p].slug, "arches": resolve_package_arches(cfg, p)} for p in pkgs])
    return 0


def _cmd_live_packages(cfg: AutomationConfig, _args: argparse.Namespace) -> int:
    _emit(
        [
            {"pkg": p, "slug": s.slug, "arches": resolve_package_arches(cfg, p, live=True)}
            for p, s in sorted(cfg.packages.items())
            if s.weekly_live_test
        ]
    )
    return 0


def _cmd_package_arches(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    _emit({"pkg": args.pkg, "arches": resolve_package_arches(cfg, args.pkg, live=args.live)})
    return 0


def _cmd_collect_context(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    log_map = {k: Path(v) for item in args.log if "=" in item for k, v in [item.split("=", 1)]}
    issue_body = ""
    if args.issue_body_file and Path(args.issue_body_file).is_file():
        issue_body = Path(args.issue_body_file).read_text(encoding="utf-8", errors="replace")
    issue_comments = ""
    if args.issue_comments_file and Path(args.issue_comments_file).is_file():
        try:
            raw_comments = json.loads(Path(args.issue_comments_file).read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw_comments, list):
                issue_comments = format_trusted_issue_comments(raw_comments)
        except json.JSONDecodeError:
            pass
    if args.base_context and Path(args.base_context).is_file():
        ctx = FailureContext.from_file(Path(args.base_context))
        if issue_comments:
            ctx.issue_comments = issue_comments
        if args.arch and not ctx.arch:
            ctx.arch = args.arch
        if args.python_target and not ctx.python_target:
            ctx.python_target = args.python_target
        if args.live:
            ctx.live = True
        ctx.write(Path(args.out))
        print(f"Merged FailureContext to {args.out}")
        return 0
    spec = cfg.packages.get(args.pkg)
    ctx = collect_failure_context(
        repo_root=cfg.repo_root,
        pkg=args.pkg,
        stage=args.stage,
        local_ver=args.local_ver,
        target_ver=args.target_ver,
        summary=args.summary,
        run_url=args.run_url,
        arch=args.arch,
        log_files=log_map,
        issue_body=issue_body,
        issue_comments=issue_comments,
        diff_base=args.diff_base,
        python_target=args.python_target,
        live=args.live,
        smoke_test_rel=spec.smoke_test_script if spec else "",
    )
    ctx.write(Path(args.out))
    print(f"Wrote FailureContext to {args.out}")
    return 0


def _cmd_notify(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    detail = args.detail
    if args.detail_file and Path(args.detail_file).is_file():
        detail = Path(args.detail_file).read_text(encoding="utf-8", errors="replace")
    log_excerpt = extract_log_excerpt([Path(p) for p in args.log_file]) if args.log_file else ""
    res = notify_event(
        cfg,
        event=args.event,
        pkg=args.pkg,
        title=args.title,
        detail=detail,
        log_excerpt=log_excerpt,
        run_url=args.run_url,
        pr_url=args.pr_url,
        local_ver=args.local_ver,
        target_ver=args.target_ver,
        stage=args.stage,
        arch=args.arch,
        python_target=args.python_target,
        live=args.live,
    )
    _emit(res, args.result_file)
    return 0


def _cmd_parse_issue_meta(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    body = args.body
    if args.body_file and Path(args.body_file).is_file():
        body = Path(args.body_file).read_text(encoding="utf-8", errors="replace")
    meta = parse_issue_meta(body, title=args.title, label=cfg.notify.github_label)
    info = extract_issue_failure_info(body)
    if info.get("run_id") and "run_id" not in meta:
        meta["run_id"] = info["run_id"]
    _emit(meta)
    return 0


def _cmd_close_issue(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    close_github_failure_issue(cfg, args.pkg, args.comment, stage=args.stage)
    return 0


def _cmd_ai_repair_gate(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    res = evaluate_repair_gate(
        cfg,
        pkg=args.pkg,
        trigger=args.trigger,
        stage=args.stage,
        force=args.force,
        notify_action=args.notify_action,
        existing_pr_branch=args.existing_pr_branch,
        context_file=Path(args.context_file) if args.context_file else None,
    )
    _emit(res, args.result_file)
    return 0


def _cmd_ai_repair(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    layout = resolve_cache_layout(
        os.environ,
        tree_dir=Path(args.tree_dir) if args.tree_dir else None,
        binpkg_dir=Path(args.binpkg_dir) if args.binpkg_dir else None,
        create_dirs=False,
    )
    sandbox = GentooSandbox(cfg, layout)
    res = run_ai_repair(
        cfg,
        Path(args.context),
        command_override=args.command,
        force=args.force,
        container_image=args.container_image,
        hot_scene=args.hot_scene,
        merry_bin=Path(args.merry_bin) if args.merry_bin else None,
        sandbox=sandbox,
        distdir=Path(args.distdir) if args.distdir else None,
        save_image=args.save_image,
        patch_out=Path(args.patch_out) if args.patch_out else None,
        trace_file=Path(args.trace_out) if args.trace_out else None,
        timeout_seconds=args.timeout_seconds,
    )
    _emit(res, args.result_file)
    return 0 if res["status"] in ("patched", "disabled", "no_changes") else 1


def _cmd_build_deps(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    zig_deps = tuple(d.strip() for d in (args.zig_deps or "").split(",") if d.strip())
    git_submodules = tuple(s.strip("/") for s in (args.git_submodules or "").split(",") if s.strip("/"))
    res = build_deps_for_package(
        cfg,
        pkg=args.pkg,
        ver=args.ver,
        kind=args.type,
        src_url=args.src_url,
        out_dir=Path(args.out_dir),
        upload=args.upload,
        options=DepsOptions(
            go_build_target=args.go_build_target,
            cargo_manifest_dir=args.cargo_manifest_dir,
            zig_manifest_dir=args.zig_manifest_dir,
            zig_deps=zig_deps,
            git_submodules=git_submodules,
            node_project_dir=args.node_project_dir,
            node_build_script=args.node_build_script,
            node_dist_dir=args.node_dist_dir,
        ),
    )
    _emit(res, args.result_file)
    return 0


def _cmd_resolve_deps(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    pkgs = list(args.pkgs or []) or _git_changed_packages(cfg.repo_root, args.base)
    res = resolve_packages_deps(cfg, pkgs, upload=not args.no_upload)
    _emit(res, args.result_file)
    return 0


def _cmd_publish_pr(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    pr_body = args.pr_body
    if args.pr_body_file and Path(args.pr_body_file).is_file():
        pr_body = Path(args.pr_body_file).read_text(encoding="utf-8", errors="replace")
    res = publish_pr(
        cfg,
        pkg=args.pkg,
        branch=args.branch,
        commit_message=args.commit_message,
        pr_title=args.pr_title,
        pr_body=pr_body,
        paths=args.path or None,
        include_extra_paths=args.include_extra_paths,
        draft=args.draft,
        auto_merge=args.auto_merge,
        keep_pr_metadata=args.keep_pr_metadata,
        skip_ci=args.skip_ci,
        close_comment=args.close_comment,
        merge_notify_title=args.merge_notify_title,
        run_url=args.run_url,
    )
    _emit(res, args.result_file)
    return 0


def _cmd_merge_pr(cfg: AutomationConfig, args: argparse.Namespace) -> int:
    res = merge_pr(
        cfg,
        pkg=args.pkg,
        pr_num=args.pr_num,
        branch=args.branch,
        pr_url=args.pr_url,
        close_comment=args.close_comment,
        notify_title=args.notify_title,
        run_url=args.run_url,
        max_attempts=args.max_attempts,
    )
    _emit(res, args.result_file)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generic Gentoo overlay automation engine")
    parser.add_argument("--repo", help="Path to overlay root (auto-detected if omitted)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("config-info", help="Emit overlay/build/ai_repair config metadata as JSON")
    p.set_defaults(func=_cmd_config_info)

    p = sub.add_parser("detect", help="Detect outdated packages & ZFS unlock alerts")
    p.add_argument("--only", help="Filter to a single package")
    p.add_argument("--throttle-failed", action="store_true", help="Skip versions that already have an open failure issue")
    p.add_argument("--skip-weekly", action="store_true", help="Skip packages with cadence='weekly' unless --only is set")
    p.add_argument("--cooldown-state", default="", help="Path to persisted cooldown first-seen JSON state file")
    p.add_argument("--cooldown-backup", default="", help="Optional local persistent backup path for cooldown state")
    p.add_argument("--ignore-cooldown", action="store_true", help="Bypass min_age_days cooldown gate (for urgent manual bumps)")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_detect)

    p = sub.add_parser("bump", help="Bump one package or --all outdated packages")
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--pkg", help="Single package category/name")
    grp.add_argument("--all", action="store_true", help="Bump all outdated packages")
    p.add_argument("--target", help="Target version for --pkg")
    p.add_argument("--upload-vendor", action="store_true")
    p.add_argument("--distdir", help="Optional directory to preserve downloaded distfiles for stage3 reuse")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_bump)

    p = sub.add_parser("render-build-script", help="Render Gentoo stage3 build & smoke-test script")
    p.add_argument("--pkg", required=True)
    p.add_argument("--live", action="store_true", help="Test 9999 live ebuild")
    p.add_argument("--overlay-mount", default="/overlay")
    p.add_argument("--log-dir", default="/build-logs")
    p.add_argument("--python-target", default="", help="Extra PYTHON_TARGETS impl to test (e.g. python3_15)")
    p.add_argument("--verify-only", action="store_true", help="Skip Portage bootstrap/buildpkg (for inside repair container)")
    p.add_argument("--out", required=True, help="Output path for generated bash script")
    p.set_defaults(func=_cmd_render_build_script)

    p = sub.add_parser("ci-cache-keys", help="Resolve Gentoo CI cache mode, directories, and actions/cache keys")
    p.add_argument("--pkg", default="")
    p.add_argument("--python-target", default="")
    p.add_argument("--tree-dir", default="")
    p.add_argument("--binpkg-dir", default="")
    p.add_argument("--result-file", default="")
    p.set_defaults(func=_cmd_ci_cache_keys)

    p = sub.add_parser("ci-build", help="Run Gentoo build-test or health-check inside unified GentooSandbox")
    p.add_argument("--mode", choices=["build-test", "health-check"], default="build-test")
    p.add_argument("--pkg", default="")
    p.add_argument("--live", action="store_true")
    p.add_argument("--python-target", default="")
    p.add_argument("--log-dir", default="/tmp/build-logs")
    p.add_argument("--tree-dir", default="")
    p.add_argument("--binpkg-dir", default="")
    p.add_argument("--distdir", default="")
    p.add_argument("--save-failure-image", default="")
    p.add_argument("--timeout-minutes", type=int, default=60)
    p.add_argument("--tree-cache-hit", action="store_true")
    p.add_argument("--result-file", default="")
    p.set_defaults(func=_cmd_ci_build)

    p = sub.add_parser("ci-repair-run", help="Run full closed-loop AI repair + clean verification pipeline (zero GH_TOKEN)")
    p.add_argument("--pkg", required=True)
    p.add_argument("--context", required=True)
    p.add_argument("--log-dir", required=True)
    p.add_argument("--use-merry-container", action="store_true")
    p.add_argument("--max-verify-rounds", type=int, default=None)
    p.add_argument("--failure-image", default="")
    p.add_argument("--live", action="store_true")
    p.add_argument("--python-target", default="")
    p.add_argument("--tree-dir", default="")
    p.add_argument("--binpkg-dir", default="")
    p.add_argument("--distdir", default="")
    p.add_argument("--command", default="")
    p.add_argument("--merry-version", default="")
    p.add_argument("--result-file", required=True)
    p.set_defaults(func=_cmd_ci_repair_run)

    p = sub.add_parser("ci-repair-publish", help="Publish verified Draft PR or post Issue diagnosis (GH_TOKEN/Telegram only)")
    p.add_argument("--pkg", required=True)
    p.add_argument("--gate-file", required=True)
    p.add_argument("--pipeline-file", default="")
    p.add_argument("--branch", required=True)
    p.add_argument("--commit-message", required=True)
    p.add_argument("--pr-title", required=True)
    p.add_argument("--pr-body", default="")
    p.add_argument("--pr-body-file", default="")
    p.add_argument("--notify-title", required=True)
    p.add_argument("--run-url", required=True)
    p.add_argument("--python-target", default="")
    p.add_argument("--live", action="store_true")
    p.add_argument("--issue-number", default="")
    p.add_argument("--is-pr", action="store_true")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--result-file", default="")
    p.set_defaults(func=_cmd_ci_repair_publish)

    p = sub.add_parser("ci-tool", help="Container-side strong-contract verification & verdict CLI (/usr/local/bin/ci-tool)")
    p.add_argument("--pkg", required=True)
    p.add_argument("--live", action="store_true")
    p.add_argument("--python-target", default="")
    tool_sub = p.add_subparsers(dest="tool_action", required=True)
    tool_sub.add_parser("pkgcheck", help="Run pkgcheck scan --color n --exit error <pkg>")
    tool_sub.add_parser("verify", help="Run isomorphic CI build/kconfig/smoke verification inside repair container")
    vp = tool_sub.add_parser("verdict", help="Validate and write structured /repair-verdict.json")
    vp.add_argument("--outcome", required=True)
    vp.add_argument("--layer", default="")
    vp.add_argument("--confidence", default="high")
    vp.add_argument("--root-cause", default="")
    vp.add_argument("--change", action="append", default=[])
    vp.add_argument("--verify", action="append", default=[])
    vp.add_argument("--risk", action="append", default=[])
    vp.add_argument("--option", action="append", default=[])
    vp.add_argument("--out", default=VERDICT_CONTAINER_PATH)
    p.set_defaults(func=_cmd_ci_tool)

    p = sub.add_parser("render-health-script", help="Render single-container full-overlay dep-resolve & URL health probe script")
    p.add_argument("--overlay-mount", default="/overlay")
    p.add_argument("--log-dir", default="/health-logs")
    p.add_argument("--out", required=True, help="Output path for generated bash script")
    p.set_defaults(func=_cmd_render_health_script)

    p = sub.add_parser("python-compat-detect", help="Detect packages needing PYTHON_COMPAT bump or EOL cleanup")
    p.add_argument("--only", help="Filter to a single package")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_python_compat_detect)

    p = sub.add_parser("python-compat-sync", help="Update PYTHON_COMPAT in all ebuilds of a package")
    p.add_argument("--pkg", required=True)
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_python_compat_sync)

    p = sub.add_parser("changed-packages", help="List packages modified relative to base ref")
    p.add_argument("--base", default="origin/master")
    p.set_defaults(func=_cmd_changed_packages)

    p = sub.add_parser("live-packages", help="List packages enabled for weekly live build tests")
    p.set_defaults(func=_cmd_live_packages)

    p = sub.add_parser("package-arches", help="Resolve supported CI architectures for a package")
    p.add_argument("--pkg", required=True)
    p.add_argument("--live", action="store_true")
    p.set_defaults(func=_cmd_package_arches)

    p = sub.add_parser("collect-context", help="Collect structured FailureContext JSON")
    p.add_argument("--pkg", required=True)
    p.add_argument("--stage", required=True)
    p.add_argument("--local-ver", default="unknown")
    p.add_argument("--target-ver", default="unknown")
    p.add_argument("--summary", required=True)
    p.add_argument("--run-url", default="")
    p.add_argument("--arch", default="", help="Target CI architecture (x64|arm64)")
    p.add_argument("--log", action="append", default=[], help="name=path log files to attach")
    p.add_argument("--issue-body-file", default="", help="Optional GitHub Issue body markdown to extract summary/log excerpts")
    p.add_argument("--issue-comments-file", default="", help="Optional JSON array of GitHub Issue comments (filtered to trusted maintainers/bots)")
    p.add_argument("--base-context", default="", help="Optional existing FailureContext JSON to enrich with issue comments/params")
    p.add_argument("--diff-base", default="", help="Optional git base ref (e.g. origin/master) for PR diff extraction")
    p.add_argument("--python-target", default="", help="Optional PYTHON_TARGETS impl (e.g. python3_15)")
    p.add_argument("--live", action="store_true", help="Failure occurred while building 9999 live ebuild")
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_collect_context)

    p = sub.add_parser("notify", help="Send event notification (GitHub Issue + Telegram)")
    p.add_argument("--event", required=True, choices=["failed", "ai_draft_pr", "zfs_unlocked", "health_alert", "merged"])
    p.add_argument("--pkg", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--detail", default="")
    p.add_argument("--detail-file", default="")
    p.add_argument("--log-file", action="append", default=[], help="Candidate log file(s) to attach tail excerpt to GitHub Issue")
    p.add_argument("--run-url", default="")
    p.add_argument("--pr-url", default="")
    p.add_argument("--local-ver", default="")
    p.add_argument("--target-ver", default="")
    p.add_argument("--stage", default="")
    p.add_argument("--arch", default="", help="Target CI architecture (x64|arm64) for structured issue metadata")
    p.add_argument("--python-target", default="", help="Optional PYTHON_TARGETS impl for structured issue metadata")
    p.add_argument("--live", action="store_true", help="Indicate 9999 live ebuild build in structured issue metadata")
    p.add_argument("--result-file", default="")
    p.set_defaults(func=_cmd_notify)

    p = sub.add_parser("parse-issue-meta", help="Extract structured metadata from a GitHub Issue body/title")
    p.add_argument("--title", default="")
    p.add_argument("--body", default="")
    p.add_argument("--body-file", default="")
    p.set_defaults(func=_cmd_parse_issue_meta)

    p = sub.add_parser("close-issue", help="Close open failure issue for a package")
    p.add_argument("--pkg", required=True)
    p.add_argument("--comment", required=True)
    p.add_argument("--stage", default="", help="Optional stage filter matching embedded autobump-meta")
    p.set_defaults(func=_cmd_close_issue)

    p = sub.add_parser("ai-repair-gate", help="Evaluate policy, stage, provider, and dedup eligibility for AI repair")
    p.add_argument("--pkg", required=True)
    p.add_argument("--trigger", default="")
    p.add_argument("--stage", default="")
    p.add_argument("--force", action="store_true")
    p.add_argument("--notify-action", default="")
    p.add_argument("--existing-pr-branch", default="")
    p.add_argument("--context-file", default="")
    p.add_argument("--result-file", default="")
    p.set_defaults(func=_cmd_ai_repair_gate)

    p = sub.add_parser("ai-repair", help="Run pluggable or containerized Merry AI repair with file-scope & credential guardrails")
    p.add_argument("--context", required=True, help="Path to FailureContext JSON")
    p.add_argument("--command", default="", help="Optional custom host command template override")
    p.add_argument("--force", action="store_true", help="Run even when [ai_repair].enabled is false (e.g. manual /ai-fix)")
    p.add_argument("--container-image", default="", help="Gentoo stage3 image (hot snapshot or clean stage3) for containerized Merry repair")
    p.add_argument("--hot-scene", action="store_true", help="Container image is a committed failed stage3 build snapshot")
    p.add_argument("--merry-bin", default="", help="Path to static Merry binary to bind-mount into the repair container")
    p.add_argument("--tree-dir", default="", help="Optional cached Gentoo Portage tree directory")
    p.add_argument("--binpkg-dir", default="", help="Optional cached CI binpkg directory")
    p.add_argument("--distdir", default="", help="Optional pre-fetched distfiles directory")
    p.add_argument("--save-image", default="", help="Optional local Docker image tag to commit on exit for warm Round 2 reuse")
    p.add_argument("--patch-out", default="", help="Optional output path for unified candidate patch artifact")
    p.add_argument("--trace-out", default="", help="Output path for JSONL trajectory log")
    p.add_argument("--timeout-seconds", type=int, default=None, help="Override ai_repair.timeout_seconds")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_ai_repair)

    p = sub.add_parser("build-deps", help="Build (and optionally upload) Go/Rust/Zig ${P}-deps.tar.xz to distfiles_repo")
    p.add_argument("--pkg", required=True, help="Package atom (category/name)")
    p.add_argument("--ver", required=True, help="Package version (e.g. 0.1.10)")
    p.add_argument("--type", required=True, choices=["go", "rust", "zig"], help="Ecosystem dependency type")
    p.add_argument("--src-url", required=True, help="Upstream source tarball URL")
    p.add_argument("--out-dir", default="/tmp/distfiles-deps", help="Output directory for ${P}-deps.tar.xz")
    p.add_argument("--go-build-target", default=".", help="Go package target for sanity build check")
    p.add_argument("--cargo-manifest-dir", default="", help="Subdirectory containing Cargo.toml if not repo root")
    p.add_argument("--zig-manifest-dir", default="", help="Subdirectory containing build.zig.zon (for zig or hybrid rust+zig)")
    p.add_argument("--zig-deps", default="", help="Optional comma-separated lazy Zig dependency names to include")
    p.add_argument("--git-submodules", default="", help="Optional comma-separated git submodule paths (or '*' for all) to bundle")
    p.add_argument("--node-project-dir", default="", help="Optional subdirectory containing package.json to prebuild static web/dist assets")
    p.add_argument("--node-build-script", default="build", help="npm script name for --node-project-dir (default: build)")
    p.add_argument("--node-dist-dir", default="dist", help="Output directory relative to --node-project-dir to bundle (default: dist)")
    p.add_argument("--upload", action="store_true", help="Upload tarball to overlay.distfiles_repo GitHub Release")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_build_deps)

    p = sub.add_parser("resolve-deps", help="Resolve __DEPS_TARBALL_URI__ placeholders & upload missing Go/Rust deps for PR packages")
    p.add_argument("--base", default="origin/master", help="Git base ref to detect changed packages when --pkgs is omitted")
    p.add_argument("--pkgs", nargs="*", help="Explicit list of category/name packages to resolve")
    p.add_argument("--no-upload", action="store_true", help="Build locally without uploading to distfiles_repo")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_resolve_deps)

    p = sub.add_parser("publish-pr", help="Commit changes on a branch, upsert a PR, and optionally auto-merge")
    p.add_argument("--pkg", required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--commit-message", required=True)
    p.add_argument("--pr-title", required=True)
    p.add_argument("--pr-body", default="")
    p.add_argument("--pr-body-file", default="")
    p.add_argument("--path", action="append", default=[], help="Explicit repo-relative path(s) to stage (defaults to --pkg)")
    p.add_argument("--include-extra-paths", action="store_true", help="Also stage ai_repair.allowed_extra_paths if present")
    p.add_argument("--draft", action="store_true")
    p.add_argument("--auto-merge", action="store_true")
    p.add_argument("--keep-pr-metadata", action="store_true", help="Do not overwrite existing PR title/body when pushing updates")
    p.add_argument("--skip-ci", action="store_true", help="Append [skip ci] trailer so already-verified bot PRs skip redundant approval-gated workflows")
    p.add_argument("--close-comment", default="", help="Optional issue close comment (supports {pr_num} placeholder)")
    p.add_argument("--merge-notify-title", default="")
    p.add_argument("--run-url", default="")
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_publish_pr)

    p = sub.add_parser("merge-pr", help="Squash-merge an open PR with rebase retries, issue closure, and notification")
    p.add_argument("--pkg", required=True)
    p.add_argument("--pr-num", required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--pr-url", default="")
    p.add_argument("--close-comment", default="")
    p.add_argument("--notify-title", default="")
    p.add_argument("--run-url", default="")
    p.add_argument("--max-attempts", type=int, default=5)
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_merge_pr)

    p = sub.add_parser("prune-cache", help="Evict stale/over-budget entries from persistent local CI cache")
    p.add_argument("--cache-root", required=True, help="Root directory of persistent local CI cache")
    p.add_argument("--binpkgs-max-gb", type=float, default=150.0)
    p.add_argument("--binpkgs-target-gb", type=float, default=110.0)
    p.add_argument("--dead-binpkg-grace-days", type=float, default=7.0)
    p.add_argument("--distfiles-max-gb", type=float, default=120.0)
    p.add_argument("--distfiles-target-gb", type=float, default=90.0)
    p.add_argument("--distfiles-max-age-days", type=float, default=60.0)
    p.add_argument("--git-max-age-days", type=float, default=90.0)
    p.add_argument("--go-cache-max-gb", type=float, default=5.0)
    p.add_argument("--go-cache-target-gb", type=float, default=3.0)
    p.add_argument("--result-file")
    p.set_defaults(func=_cmd_prune_cache)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(Path(args.repo) if args.repo else None)
    return int(args.func(cfg, args))
