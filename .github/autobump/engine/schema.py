"""Strongly-typed declarative configuration loader for metadata/autobump.toml."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

BuildMode = Literal["emerge-full", "emerge-bin", "kernel-sources", "dep-resolve"]
MergePolicy = Literal["auto-merge", "pr-only", "issue-only"]
Cadence = Literal["daily", "weekly"]
CooldownMode = Literal["latest", "snapshot"]
RetentionType = Literal["replace", "keep-latest"]
RetentionGuard = Literal["none", "keep-last-zfs-compatible"]
DetectType = Literal["none", "nvchecker", "wechat-head", "github-release"]

VALID_BUILD_MODES: frozenset[str] = frozenset({"emerge-full", "emerge-bin", "kernel-sources", "dep-resolve"})
VALID_ARCHES: frozenset[str] = frozenset({"x64", "arm64"})
VALID_POLICIES: frozenset[str] = frozenset({"auto-merge", "pr-only", "issue-only"})
VALID_CADENCES: frozenset[str] = frozenset({"daily", "weekly"})
VALID_COOLDOWN_MODES: frozenset[str] = frozenset({"latest", "snapshot"})
VALID_RETENTION_TYPES: frozenset[str] = frozenset({"replace", "keep-latest"})
VALID_RETENTION_GUARDS: frozenset[str] = frozenset({"none", "keep-last-zfs-compatible"})
VALID_DETECT_TYPES: frozenset[str] = frozenset({"none", "nvchecker", "wechat-head", "github-release"})
VALID_TELEGRAM_EVENTS: frozenset[str] = frozenset({"failed", "ai_draft_pr", "zfs_unlocked", "health_alert", "merged"})
VALID_AI_TRIGGERS: frozenset[str] = frozenset(
    {"autobump", "autobump-arm64", "python-compat", "weekly-live", "weekly-health", "manual"}
)
DEFAULT_AI_TRIGGERS: tuple[str, ...] = (
    "autobump",
    "autobump-arm64",
    "python-compat",
    "weekly-live",
    "weekly-health",
)
DEFAULT_REPAIRABLE_STAGES: tuple[str, ...] = (
    "bump",
    "pkgcheck",
    "build-test",
    "arm64-build-test",
    "weekly-live",
    "weekly-health",
)
VALID_PACKAGE_KEYS: frozenset[str] = frozenset(
    {
        "detect",
        "strategy",
        "cadence",
        "min_age_days",
        "cooldown_mode",
        "depends_on",
        "retention",
        "policy",
        "build",
        "smoke_test_script",
        "weekly_live_test",
    }
)


class ConfigError(ValueError):
    """Raised when metadata/autobump.toml contains invalid configuration."""


@dataclass(frozen=True)
class OverlayConfig:
    name: str
    repository: str
    base_branch: str
    maintainer: str
    distfiles_repo: str = ""

    @property
    def effective_distfiles_repo(self) -> str:
        return self.distfiles_repo or self.repository


@dataclass(frozen=True)
class DetectDefaults:
    default_min_age_days: int = 0


@dataclass(frozen=True)
class BuildDefaults:
    stage3_image: str = "docker.io/gentoo/stage3:systemd"
    ci_base_image: str = ""
    profile: str = "default/linux/amd64/23.0/desktop/systemd"
    use_binhost: bool = True
    binhost_uri: str = "https://distfiles.gentoo.org/releases/amd64/binpackages/23.0/x86-64/"


@dataclass(frozen=True)
class NotifyConfig:
    github_issue: bool = True
    github_label: str = "autobump-failed"
    telegram: bool = True
    telegram_events: tuple[str, ...] = ("failed", "ai_draft_pr", "zfs_unlocked", "health_alert")


@dataclass(frozen=True)
class AIRepairConfig:
    enabled: bool = False
    mode: str = "draft-pr"
    timeout_seconds: int = 7200
    auto_triggers: tuple[str, ...] = DEFAULT_AI_TRIGGERS
    repairable_stages: tuple[str, ...] = DEFAULT_REPAIRABLE_STAGES
    max_verify_rounds: int = 2
    max_auto_repairs_per_run: int = 3
    allow_package_smoke_edit: bool = True
    allowed_extra_paths: tuple[str, ...] = ("licenses/",)
    command: str = ""


@dataclass(frozen=True)
class HealthConfig:
    probe_urls: tuple[str, ...] = ()
    probe_packages: tuple[str, ...] = ()
    untracked_packages: tuple[str, ...] = ()


@dataclass(frozen=True)
class BuildSpec:
    mode: BuildMode = "dep-resolve"
    use: tuple[str, ...] = ()
    use_sets: tuple[tuple[str, ...], ...] = ()
    extra_pkgs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    arches: tuple[str, ...] = ()
    test: bool = False
    check_kconfig: bool = False

    def effective_use_sets(self) -> tuple[tuple[str, ...], ...]:
        if self.use_sets:
            return self.use_sets
        if self.use:
            return (self.use,)
        return ((),)


@dataclass(frozen=True)
class RetentionSpec:
    type: RetentionType = "replace"
    count: int = 1
    guard: RetentionGuard = "none"


@dataclass(frozen=True)
class PackageSpec:
    pkg: str
    detect: dict[str, Any] = field(default_factory=dict)
    strategy: str = ""
    strategy_opts: dict[str, Any] = field(default_factory=dict)
    cadence: Cadence = "daily"
    min_age_days: int | None = None
    cooldown_mode: CooldownMode = "latest"
    depends_on: tuple[str, ...] = ()
    retention: RetentionSpec = field(default_factory=RetentionSpec)
    policy: MergePolicy = "pr-only"
    build: BuildSpec = field(default_factory=BuildSpec)
    smoke_test_script: str = ""
    weekly_live_test: bool = False

    @property
    def slug(self) -> str:
        return self.pkg.replace("/", "-")

    @property
    def category(self) -> str:
        return self.pkg.split("/", 1)[0]

    @property
    def pn(self) -> str:
        return self.pkg.split("/", 1)[1]


@dataclass(frozen=True)
class AutomationConfig:
    repo_root: Path
    overlay: OverlayConfig
    build: BuildDefaults
    notify: NotifyConfig
    ai_repair: AIRepairConfig
    packages: dict[str, PackageSpec]
    health: HealthConfig = field(default_factory=HealthConfig)
    detect: DetectDefaults = field(default_factory=DetectDefaults)

    def get_package(self, pkg: str) -> PackageSpec:
        if pkg not in self.packages:
            raise KeyError(f"Package '{pkg}' is not declared in metadata/autobump.toml")
        return self.packages[pkg]

    def effective_min_age_days(self, pkg: str) -> int:
        spec = self.get_package(pkg)
        return self.detect.default_min_age_days if spec.min_age_days is None else spec.min_age_days


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "metadata" / "autobump.toml").is_file():
            return candidate
    fallback = Path(__file__).resolve().parents[3]
    if (fallback / "metadata" / "autobump.toml").is_file():
        return fallback
    raise FileNotFoundError("Could not locate metadata/autobump.toml in repository")


def _parse_non_negative_int(label: str, raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ConfigError(f"{label} must be a non-negative integer, got {raw!r}")
    return raw


def _parse_build_spec(pkg: str, raw: dict[str, Any]) -> BuildSpec:
    mode = raw.get("mode", "dep-resolve")
    if mode not in VALID_BUILD_MODES:
        raise ConfigError(f"{pkg}: invalid build.mode '{mode}' (expected one of {sorted(VALID_BUILD_MODES)})")
    use = tuple(str(u) for u in raw.get("use", ()))
    use_sets = tuple(tuple(str(u) for u in s) for s in raw.get("use_sets", ()))
    extra_pkgs = tuple(str(p) for p in raw.get("extra_pkgs", ()))
    raw_env = raw.get("env", {})
    if not isinstance(raw_env, dict):
        raise ConfigError(f"{pkg}: build.env must be a table of KEY = VALUE strings")
    env = {str(k): str(v) for k, v in raw_env.items()}
    arches = tuple(str(a) for a in raw.get("arches", ()))
    bad_arches = set(arches) - VALID_ARCHES
    if bad_arches:
        raise ConfigError(f"{pkg}: invalid build.arches {sorted(bad_arches)} (expected subset of {sorted(VALID_ARCHES)})")
    return BuildSpec(
        mode=mode,
        use=use,
        use_sets=use_sets,
        extra_pkgs=extra_pkgs,
        env=env,
        arches=arches,
        test=bool(raw.get("test", False)),
        check_kconfig=bool(raw.get("check_kconfig", False)),
    )


def _parse_retention_spec(pkg: str, raw: dict[str, Any]) -> RetentionSpec:
    rtype = raw.get("type", "replace")
    if rtype not in VALID_RETENTION_TYPES:
        raise ConfigError(f"{pkg}: invalid retention.type '{rtype}'")
    guard = raw.get("guard", "none")
    if guard not in VALID_RETENTION_GUARDS:
        raise ConfigError(f"{pkg}: invalid retention.guard '{guard}'")
    count = int(raw.get("count", 1))
    if count < 1:
        raise ConfigError(f"{pkg}: retention.count must be >= 1, got {count}")
    return RetentionSpec(type=rtype, count=count, guard=guard)


def _parse_strategy_spec(pkg: str, raw: Any) -> tuple[str, dict[str, Any]]:
    if raw is None or raw == "":
        return "", {}
    if isinstance(raw, str):
        return raw.strip(), {}
    if isinstance(raw, dict):
        stype = raw.get("type", "")
        if not isinstance(stype, str) or not stype.strip():
            raise ConfigError(f"{pkg}: strategy table must define a non-empty string 'type'")
        opts = {str(k): v for k, v in raw.items() if k != "type"}
        if "extra_dists" in opts:
            raw_extra = opts["extra_dists"]
            if not isinstance(raw_extra, list | tuple):
                raise ConfigError(f"{pkg}: strategy.extra_dists must be a list of tables")
            for idx, entry in enumerate(raw_extra):
                if not isinstance(entry, dict) or not entry.get("url_template") or not entry.get("dist_template"):
                    raise ConfigError(
                        f"{pkg}: strategy.extra_dists[{idx}] must define url_template and dist_template"
                    )
        if "preserve_dists" in opts and not isinstance(opts["preserve_dists"], list | tuple):
            raise ConfigError(f"{pkg}: strategy.preserve_dists must be a list of filename globs")
        if "deps" in opts and not isinstance(opts["deps"], list | tuple):
            raise ConfigError(f"{pkg}: strategy.deps must be a list of dependency names")
        if "submodules" in opts:
            subs = opts["submodules"]
            if not isinstance(subs, bool) and (
                not isinstance(subs, list | tuple) or not all(isinstance(s, str) and s.strip() for s in subs)
            ):
                raise ConfigError(f"{pkg}: strategy.submodules must be a boolean or list of submodule paths")
        if "zig" in opts:
            zcfg = opts["zig"]
            if not isinstance(zcfg, dict):
                raise ConfigError(f"{pkg}: strategy.zig must be a table")
            if "deps" in zcfg and not isinstance(zcfg["deps"], list | tuple):
                raise ConfigError(f"{pkg}: strategy.zig.deps must be a list of Zig dependency names")
        if "node_build" in opts:
            ncfg = opts["node_build"]
            if not isinstance(ncfg, dict):
                raise ConfigError(f"{pkg}: strategy.node_build must be a table")
            ndir = ncfg.get("dir")
            if not isinstance(ndir, str) or not ndir.strip():
                raise ConfigError(f"{pkg}: strategy.node_build.dir must be a non-empty string")
            if "script" in ncfg and (not isinstance(ncfg["script"], str) or not ncfg["script"].strip()):
                raise ConfigError(f"{pkg}: strategy.node_build.script must be a non-empty string")
            if "dist_dir" in ncfg and (not isinstance(ncfg["dist_dir"], str) or not ncfg["dist_dir"].strip()):
                raise ConfigError(f"{pkg}: strategy.node_build.dist_dir must be a non-empty string")
        return stype.strip(), opts
    raise ConfigError(f"{pkg}: strategy must be a string or a table with 'type'")


def load_config(repo_root: Path | None = None) -> AutomationConfig:
    root = find_repo_root(repo_root)
    raw = tomllib.loads((root / "metadata" / "autobump.toml").read_text(encoding="utf-8"))

    ov = raw.get("overlay", {})
    repo_name_file = root / "profiles" / "repo_name"
    overlay_name = ov.get("name") or (repo_name_file.read_text(encoding="utf-8").strip() if repo_name_file.is_file() else "")
    if not overlay_name:
        raise ConfigError("overlay.name is missing and profiles/repo_name does not exist")
    overlay = OverlayConfig(
        name=overlay_name,
        repository=ov.get("repository", ""),
        base_branch=ov.get("base_branch", "master"),
        maintainer=ov.get("maintainer", ""),
        distfiles_repo=ov.get("distfiles_repo", ""),
    )

    dt = raw.get("detect", {})
    if not isinstance(dt, dict):
        raise ConfigError("[detect] must be a table")
    detect_defaults = DetectDefaults(
        default_min_age_days=_parse_non_negative_int(
            "detect.default_min_age_days", dt.get("default_min_age_days", 0)
        )
    )

    bd = raw.get("build", {})
    build = BuildDefaults(
        stage3_image=bd.get("stage3_image", BuildDefaults.stage3_image),
        ci_base_image=str(bd.get("ci_base_image", "")).strip(),
        profile=bd.get("profile", BuildDefaults.profile),
        use_binhost=bool(bd.get("use_binhost", True)),
        binhost_uri=bd.get("binhost_uri", BuildDefaults.binhost_uri),
    )

    nt = raw.get("notify", {})
    tg_events = tuple(nt.get("telegram_events", NotifyConfig.telegram_events))
    unknown_events = set(tg_events) - VALID_TELEGRAM_EVENTS
    if unknown_events:
        raise ConfigError(f"notify.telegram_events contains unknown events: {sorted(unknown_events)}")
    notify = NotifyConfig(
        github_issue=bool(nt.get("github_issue", True)),
        github_label=nt.get("github_label", "autobump-failed"),
        telegram=bool(nt.get("telegram", True)),
        telegram_events=tg_events,
    )

    ai = raw.get("ai_repair", {})
    ai_timeout = int(ai.get("timeout_seconds", AIRepairConfig.timeout_seconds))
    if ai_timeout < 30:
        raise ConfigError(f"ai_repair.timeout_seconds must be >= 30, got {ai_timeout}")
    ai_triggers = tuple(str(t) for t in ai.get("auto_triggers", DEFAULT_AI_TRIGGERS))
    unknown_triggers = set(ai_triggers) - VALID_AI_TRIGGERS
    if unknown_triggers:
        raise ConfigError(f"ai_repair.auto_triggers contains unknown triggers: {sorted(unknown_triggers)}")
    ai_stages = tuple(str(s) for s in ai.get("repairable_stages", DEFAULT_REPAIRABLE_STAGES))
    max_verify_rounds = int(ai.get("max_verify_rounds", AIRepairConfig.max_verify_rounds))
    if max_verify_rounds < 1 or max_verify_rounds > 5:
        raise ConfigError(f"ai_repair.max_verify_rounds must be in 1..5, got {max_verify_rounds}")
    max_auto_repairs = int(ai.get("max_auto_repairs_per_run", AIRepairConfig.max_auto_repairs_per_run))
    if max_auto_repairs < 1:
        raise ConfigError(f"ai_repair.max_auto_repairs_per_run must be >= 1, got {max_auto_repairs}")
    ai_repair = AIRepairConfig(
        enabled=bool(ai.get("enabled", False)),
        mode=ai.get("mode", "draft-pr"),
        timeout_seconds=ai_timeout,
        auto_triggers=ai_triggers,
        repairable_stages=ai_stages,
        max_verify_rounds=max_verify_rounds,
        max_auto_repairs_per_run=max_auto_repairs,
        allow_package_smoke_edit=bool(ai.get("allow_package_smoke_edit", True)),
        allowed_extra_paths=tuple(ai.get("allowed_extra_paths", ("licenses/",))),
        command=ai.get("command", ""),
    )

    raw_packages: dict[str, dict[str, Any]] = {
        pkg: dict(pdata) for pkg, pdata in raw.get("packages", {}).items()
    }
    # Optional drop-in package configs under metadata/autobump.d/**/*.toml (prevents merge conflicts in large overlays)
    dropin_dir = root / "metadata" / "autobump.d"
    if dropin_dir.is_dir():
        for dropin in sorted(dropin_dir.rglob("*.toml")):
            d_raw = tomllib.loads(dropin.read_text(encoding="utf-8"))
            if "packages" in d_raw and isinstance(d_raw["packages"], dict):
                for pkg, pdata in d_raw["packages"].items():
                    raw_packages[pkg] = dict(pdata)
            elif "pkg" in d_raw:
                pkg = str(d_raw["pkg"])
                raw_packages[pkg] = {k: v for k, v in d_raw.items() if k != "pkg"}

    packages: dict[str, PackageSpec] = {}
    for pkg, pdata in sorted(raw_packages.items()):
        if "/" not in pkg:
            raise ConfigError(f"Invalid package atom '{pkg}': expected 'category/name'")
        if "smoke_test" in pdata:
            raise ConfigError(
                f"{pkg}: inline 'smoke_test' is disallowed in autobump.toml; "
                f"create .github/smoke/{pkg}.sh (auto-discovered) or set smoke_test_script"
            )
        unknown_keys = sorted(set(pdata) - VALID_PACKAGE_KEYS)
        if unknown_keys:
            raise ConfigError(
                f"{pkg}: unsupported top-level keys {unknown_keys} "
                f"(strategy-specific options belong inside strategy = {{ type = ..., ... }})"
            )
        detect = dict(pdata.get("detect", {"type": "none"}))
        dtype = detect.get("type", "none")
        if dtype not in VALID_DETECT_TYPES:
            raise ConfigError(f"{pkg}: invalid detect.type '{dtype}'")
        if dtype == "github-release":
            repo = detect.get("github")
            if not isinstance(repo, str) or "/" not in repo.strip():
                raise ConfigError(f"{pkg}: detect.type='github-release' requires detect.github = 'owner/repo'")
            if "include_prereleases" in detect and not isinstance(detect["include_prereleases"], bool):
                raise ConfigError(f"{pkg}: detect.include_prereleases must be a boolean")
            if "per_page" in detect:
                pp = detect["per_page"]
                if isinstance(pp, bool) or not isinstance(pp, int) or not (1 <= pp <= 100):
                    raise ConfigError(f"{pkg}: detect.per_page must be an integer between 1 and 100")
            if "required_assets" in detect:
                ra = detect["required_assets"]
                if not isinstance(ra, list | tuple) or not all(isinstance(a, str) and a.strip() for a in ra):
                    raise ConfigError(f"{pkg}: detect.required_assets must be a list of non-empty asset templates")
            for rx_key in ("include_regex", "from_pattern"):
                if rx_key in detect:
                    rx_val = detect[rx_key]
                    if not isinstance(rx_val, str):
                        raise ConfigError(f"{pkg}: detect.{rx_key} must be a regex string")
                    try:
                        re.compile(rx_val)
                    except re.error as exc:
                        raise ConfigError(f"{pkg}: invalid detect.{rx_key} regex: {exc}") from exc
        strategy, strategy_opts = _parse_strategy_spec(pkg, pdata.get("strategy", ""))
        policy = pdata.get("policy", "pr-only")
        if policy not in VALID_POLICIES:
            raise ConfigError(f"{pkg}: invalid policy '{policy}'")
        cadence = pdata.get("cadence", "daily")
        if cadence not in VALID_CADENCES:
            raise ConfigError(f"{pkg}: invalid cadence '{cadence}' (expected one of {sorted(VALID_CADENCES)})")
        min_age_days = (
            _parse_non_negative_int(f"{pkg}: min_age_days", pdata["min_age_days"])
            if "min_age_days" in pdata
            else None
        )
        cooldown_mode = pdata.get("cooldown_mode", "latest")
        if cooldown_mode not in VALID_COOLDOWN_MODES:
            raise ConfigError(
                f"{pkg}: invalid cooldown_mode '{cooldown_mode}' (expected one of {sorted(VALID_COOLDOWN_MODES)})"
            )
        raw_deps = pdata.get("depends_on", ())
        if not isinstance(raw_deps, list | tuple) or not all(
            isinstance(d, str) and "/" in d.strip() for d in raw_deps
        ):
            raise ConfigError(f"{pkg}: depends_on must be a list of 'category/name' package atoms")
        depends_on = tuple(d.strip() for d in raw_deps)
        if pkg in depends_on:
            raise ConfigError(f"{pkg}: depends_on cannot reference itself")

        smoke_script = str(pdata.get("smoke_test_script", "")).strip()
        if smoke_script:
            if not (root / smoke_script).is_file():
                raise ConfigError(f"{pkg}: smoke_test_script '{smoke_script}' does not exist")
        else:
            # Convention over configuration: auto-discover .github/smoke/<cat>/<pn>.sh if present
            convention = f".github/smoke/{pkg}.sh"
            if (root / convention).is_file():
                smoke_script = convention

        packages[pkg] = PackageSpec(
            pkg=pkg,
            detect=detect,
            strategy=strategy,
            strategy_opts=strategy_opts,
            cadence=cadence,
            min_age_days=min_age_days,
            cooldown_mode=cooldown_mode,
            depends_on=depends_on,
            retention=_parse_retention_spec(pkg, dict(pdata.get("retention", {}))),
            policy=policy,
            build=_parse_build_spec(pkg, dict(pdata.get("build", {}))),
            smoke_test_script=smoke_script,
            weekly_live_test=bool(pdata.get("weekly_live_test", False)),
        )

    for pkg, spec in packages.items():
        for dep in spec.depends_on:
            if dep not in packages:
                raise ConfigError(f"{pkg}: depends_on references undeclared package '{dep}'")

    # Reject dependency cycles in depends_on
    visiting: set[str] = set()
    visited: set[str] = set()

    def _check_cycle(node: str) -> None:
        if node in visited:
            return
        if node in visiting:
            raise ConfigError(f"depends_on cycle detected involving '{node}'")
        visiting.add(node)
        for dep in packages[node].depends_on:
            _check_cycle(dep)
        visiting.remove(node)
        visited.add(node)

    for pkg in packages:
        _check_cycle(pkg)

    hl = raw.get("health", {})
    probe_urls = tuple(str(u) for u in hl.get("probe_urls", ()))
    probe_packages = tuple(str(p) for p in hl.get("probe_packages", ()))
    untracked_packages = tuple(str(p) for p in hl.get("untracked_packages", ()))
    for ppkg in probe_packages:
        if ppkg not in packages:
            raise ConfigError(f"health.probe_packages references undeclared package '{ppkg}'")
    health = HealthConfig(
        probe_urls=probe_urls,
        probe_packages=probe_packages,
        untracked_packages=untracked_packages,
    )

    return AutomationConfig(
        repo_root=root,
        overlay=overlay,
        build=build,
        notify=notify,
        ai_repair=ai_repair,
        packages=packages,
        health=health,
        detect=detect_defaults,
    )


def generate_nvchecker_toml(
    cfg: AutomationConfig,
    dest: Path,
    oldver: Path,
    newver: Path,
    *,
    only_pkgs: set[str] | None = None,
) -> Path:
    """Materialize a runtime nvchecker.toml from metadata/autobump.toml (single source of truth)."""

    def _toml_val(val: Any) -> str:
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, str):
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        raise TypeError(f"Unsupported nvchecker TOML value: {val!r}")

    lines = [
        "[__config__]",
        f"oldver = {_toml_val(str(oldver))}",
        f"newver = {_toml_val(str(newver))}",
        "",
    ]
    for pkg, spec in sorted(cfg.packages.items()):
        if spec.detect.get("type") != "nvchecker":
            continue
        if only_pkgs is not None and pkg not in only_pkgs:
            continue
        lines.append(f'["{pkg}"]')
        for k, v in spec.detect.items():
            if k == "type":
                continue
            lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines), encoding="utf-8")
    return dest
