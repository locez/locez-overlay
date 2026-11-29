"""Core Strategy Protocol, StrategyPlugin hooks, and BumpContext shared by all bump plugins."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..schema import AutomationConfig, PackageSpec


@dataclass(frozen=True)
class BumpContext:
    cfg: AutomationConfig
    spec: PackageSpec
    target_ver: str
    work: Path
    upload_vendor: bool = False

    @property
    def repo_root(self) -> Path:
        return self.cfg.repo_root

    @property
    def pkg_dir(self) -> Path:
        return self.cfg.repo_root / self.spec.pkg


class Strategy(Protocol):
    def __call__(self, ctx: BumpContext) -> str | None:
        """Apply bump for ctx; optionally return resolved final version string."""
        ...


LocalVersionFn = Callable[[Path, str], str | None]
CustomDetectFn = Callable[[AutomationConfig, PackageSpec], tuple[str, str] | None]
GuardAlertFn = Callable[[AutomationConfig, list[str]], tuple[list[dict[str, str]], list[dict[str, str]]]]
ValidateOptsFn = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class StrategyPlugin:
    """Declarative plugin descriptor inverting dependencies from core engine into plugins."""

    bump: Strategy
    local_version: LocalVersionFn | None = None
    detect_type: str = ""
    detect: CustomDetectFn | None = None
    guard_type: str = ""
    check_alerts: GuardAlertFn | None = None
    validate_opts: ValidateOptsFn | None = None
