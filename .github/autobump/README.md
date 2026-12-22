# Overlay Automation & Auto-Bump System

This directory contains a **zero-dependency (Python 3.11+ stdlib), overlay-agnostic** automation engine that powers automated version bumps, `PYTHON_COMPAT` sync, offline Go/Rust/Zig dependency bundling, multi-architecture Gentoo `stage3` verification, and guarded AI repair for this overlay.

All overlay-specific settings and per-package policies live declaratively in [`metadata/autobump.toml`](../../metadata/autobump.toml); integration smoke tests live in [`.github/smoke/`](../smoke/).

---

## Architecture Overview

The system follows a strict layered design — **thin GitHub Actions workflows** orchestrating **reusable Composite Actions** and a **self-contained Python engine**:

```text
metadata/autobump.toml + .github/smoke/<cat>/<pn>.sh   (Declarative SSOT)
        │
        ▼
.github/docker/                                          (Zero-secret multi-arch GHCR CI base image)
  ├── Dockerfile.ci-base Pre-baked Gentoo stage3 (desktop/systemd, pkgcheck, git, ccache, sccache, merry)
  ├── .dockerignore      Blocks all build context files from entering image layers
  └── audit-ci-base.sh   Pre-push secret-leak & tool-hygiene verifier
        │
        ▼
.github/autobump/engine/                                (Core Python engine & plugins)
  ├── schema.py          Strong config validation & runtime nvchecker.toml generation
  ├── detect.py          Update discovery, plugin custom detectors, guard alerts, failure throttling
  ├── plugins/           Bump strategies (pypi, github-release, go/rust/zig-vendor, kernels, apps…)
  ├── deps/              Deterministic Go/Rust/Zig offline ${P}-deps.tar.xz builder & uploader
  ├── builder.py         Gentoo stage3 container script renderer (build-test, pkgcheck, health-check)
  ├── sandbox.py         Unified Docker/Gentoo container runtime, cache resolver, timeout & ownership
  ├── cache.py           Persistent local CI cache eviction & disk-budget pruning (`prune-cache`)
  ├── git_pr.py          Canonical branch / PR / rebase-retry auto-merge / issue-close helper
  ├── notify.py          Deduped GitHub Issue (with structured metadata) & Telegram notifications
  ├── python_compat.py   Gentoo profiles/desc/python_targets.desc sync
  ├── repair_diag.py     Pre-flight triage, infra-error classification, verdict markdown, patch export, telemetry
  ├── repair.py          Containerized Merry runner with read-only secret files, `ci-tool` & scope guardrails
  └── pipeline.py        Full-Python closed-loop AI repair orchestrator (strictly split run vs publish phases)
        │
        ▼
.github/actions/                                        (Thin GitHub Actions wrappers)
  ├── gentoo-build-test/ Thin `actions/cache` wrapper delegating to `main.py ci-build` (`GentooSandbox`)
  ├── ai-repair-flow/    Process-isolated wrapper delegating to `ci-repair-run` (AI secrets) & `ci-repair-publish` (GH/TG secrets)
  └── cross-arch-verify/ Shared complementary-arch `stage3` verifier & PR comment reporter for AI Draft PRs
        │
        ▼
.github/workflows/                                      (Thin event triggers & runner routing)
```

---

## Workflow Triggers & Schedules

| Workflow | Trigger / Schedule (UTC) | Runner Routing | What It Does |
| :--- | :--- | :--- | :--- |
| [`ci-base-image.yml`](../workflows/ci-base-image.yml) | Daily `02:00` + `push` (`.github/docker/**`) + `workflow_dispatch` (never `pull_request`) | Ephemeral `ubuntu-latest` + `ubuntu-24.04-arm` | Builds, security-audits, and publishes the zero-secret multi-arch `ghcr.io/<repo>-ci-base:latest` runtime |
| [`autobump.yml`](../workflows/autobump.yml) + [`_autobump-package.yml`](../workflows/_autobump-package.yml) | Daily `02:00` + `workflow_dispatch` | `self-hosted` X64 → (if needed) `self-hosted` ARM64 | Detects outdated packages and fans out each package into an independent X64 → ARM64 → auto-merge pipeline |
| [`python-compat.yml`](../workflows/python-compat.yml) | Weekly Mon `03:00` + `workflow_dispatch` | `self-hosted` X64 | Syncs `PYTHON_COMPAT` with official Gentoo `python_targets.desc`, builds/tests against the newest target, and auto-merges |
| [`weekly-health.yml`](../workflows/weekly-health.yml) | Weekly Mon `04:00` + `workflow_dispatch` | `self-hosted` X64 (`9999` routed by arch) | Runs a full-overlay `emerge --pretend` sweep + signer/upstream URL health probes, and builds all `weekly_live_test = true` `9999` live ebuilds |
| [`pkgcheck.yml`](../workflows/pkgcheck.yml) | `push` / `pull_request` + Weekly Mon `00:00` | Trusted: `self-hosted` X64; Fork PR: `ubuntu-latest` | Runs engine unit tests, Cloudflare Worker tests, YAML syntax check, and `pkgcheck` (offline on push/PR, `--net` on weekly schedule) |
| [`build-test.yml`](../workflows/build-test.yml) | `push` / `pull_request` (skips `*.md` and `github-actions[bot]`) + `workflow_dispatch` / `workflow_call` | Trusted: `self-hosted` X64/ARM64; Fork PR: `ubuntu-latest` / `ubuntu-24.04-arm` | Resolves changed packages (including `autobump.toml` edits and `.github/smoke/_shared/*` dependents) and runs `pkgcheck` + `gentoo-build-test` |
| [`build-deps.yml`](../workflows/build-deps.yml) | Maintainer PR comment `/build-deps` + `workflow_dispatch` | Always ephemeral `ubuntu-latest` | Resolves `__DEPS_TARBALL_URI__` placeholders in PR ebuilds, builds/reuses `${P}-deps.tar.xz` in `distfiles_repo`, verifies via `pkgcheck` + `stage3`, and pushes back to the PR branch |
| [`ai-repair.yml`](../workflows/ai-repair.yml) | Maintainer Issue/PR comment `/ai-fix [--arch x64\|arm64]` + `workflow_dispatch` | `self-hosted` X64 or ARM64 (+ `cross-arch-verify`) | Parses structured `<!-- autobump-meta -->`, runs `ai-repair-flow` on the target arch, opens/updates a verified Draft PR, and verifies the complementary arch automatically |

---

## Auto-Bump Pipeline Flow

```mermaid
flowchart TD
    T["Daily 02:00 UTC / Manual dispatch"] --> D["detect (X64): nvchecker + plugin detectors + ZFS guard alerts"]
    D -->|"Tue-Sun: --throttle-failed --skip-weekly<br/>Mon / Manual: full check"| M{"Outdated packages?"}
    M -->|"No"| Z["Report detection errors / ZFS unlock alerts"]
    M -->|"Yes: matrix fan-out"| P["Per-package Reusable Workflow (_autobump-package.yml)"]

    subgraph PerPkg["Independent per-package DAG (no cross-package blocking)"]
        P --> X64["bump-and-verify-x64 (X64)<br/>bump → check new ebuild KEYWORDS → pkgcheck → stage3 (X64)"]
        X64 -->|"X64 pass (X64-only)"| M1["publish-pr --auto-merge<br/>open PR → squash merge (5 rebase retries) → close issue → notify"]
        X64 -->|"X64 pass (supports ARM64)"| PR["publish-pr (open/update PR)<br/>pass pr_num & branch via job outputs"]
        PR --> ARM["verify-arm64-and-merge (ARM64)<br/>checkout PR branch → stage3 (ARM64)"]
        ARM -->|"ARM64 pass"| M2["merge-pr<br/>squash merge (5 rebase retries) → close issue → notify"]
        ARM -->|"ARM64 fail"| AF["Keep PR open + upload logs + notify failure"]
        X64 -->|"Any stage fails"| FAIL["collect-context + notify (GitHub Issue with autobump-meta + Telegram)<br/>→ ai-repair-flow (Draft PR only, never auto-merges)"]
    end
```

### Key Behavioral Details

- **No cross-package ARM64 blocking**: Each updated package runs its own `_autobump-package.yml` instance. As soon as a package finishes X64 verification, its ARM64 verification and auto-merge start immediately without waiting for slower packages in the same run.
- **Structured failure throttling**: Failed bumps open (or update) a single deduplicated GitHub Issue per package containing a machine-readable `<!-- autobump-meta: {...} -->` footer. On Tue–Sun scheduled runs, `--throttle-failed` skips re-attempting the exact same failing `(pkg, version)`. Mondays and manual runs always re-check everything. Once a subsequent bump merges, the open failure issue is closed automatically.
- **No duplicate CI runs on bot PRs**: `autobump`, `python-compat`, and `ai-repair` already run `pkgcheck` + `gentoo-build-test` before opening PRs, so `build-test.yml` skips events triggered by `github-actions[bot]`. If a human pushes follow-up edits to a bot PR (including `[AI Draft]` PRs), `build-test.yml` automatically triggers to verify the changes.
- **Security isolation for external PRs**: Untrusted fork PRs never execute on self-hosted runners (`pkgcheck.yml` and `build-test.yml` route them to GitHub-hosted runners; `build-deps.yml` always runs on `ubuntu-latest` and checks out `.github/autobump` and `.github/actions` from the trusted base branch).

---

## Contributing Packages & Using the Automation

### 1. Registering a Package

1. Add the ebuild, thin `Manifest`, and `metadata.xml` under `<category>/<pn>/`.
2. Add a `[packages."<category>/<pn>"]` block to [`metadata/autobump.toml`](../../metadata/autobump.toml) (or a drop-in file under `metadata/autobump.d/`):
   ```toml
   [packages."category/example"]
   detect = { type = "nvchecker", source = "github", github = "owner/repo", use_latest_release = true, prefix = "v" }
   strategy = { type = "github-release", url_template = "https://github.com/owner/repo/releases/download/v{ver}/example-{ver}.tar.xz", dist_template = "example-{ver}.tar.xz" }
   retention = { type = "replace" }
   policy = "auto-merge"
   build = { mode = "emerge-full", test = true }
   ```
3. Add an integration smoke test script at `.github/smoke/<category>/<pn>.sh` (auto-discovered by `schema.py`; shared helpers live in `.github/smoke/_shared/`).

### 2. Go / Rust / Zig Offline Deps via `/build-deps`

Contributors without push access to the `distfiles_repo` can put `__DEPS_TARBALL_URI__` in `SRC_URI`:

```bash
SRC_URI="
	https://github.com/owner/${PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	__DEPS_TARBALL_URI__
"
```

After opening a PR, a maintainer comments `/build-deps`. CI builds (or reuses an existing) `${P}-deps.tar.xz` in `overlay.distfiles_repo`, replaces the placeholder, updates `Manifest`, verifies with `pkgcheck` + `stage3`, and pushes the verified commit back to the PR branch.

### 3. Local CLI Debugging & Verification

Always set `PYTHONDONTWRITEBYTECODE=1` to avoid creating `__pycache__/` in the overlay tree:

```bash
# Inspect parsed overlay configuration
PYTHONDONTWRITEBYTECODE=1 python3 .github/autobump/main.py config-info

# Preview the exact bash script executed inside gentoo/stage3
PYTHONDONTWRITEBYTECODE=1 python3 .github/autobump/main.py render-build-script \
  --pkg dev-python/pure-protobuf --out /tmp/test.sh

# Dry-run version detection for a single package (requires nvchecker)
PYTHONDONTWRITEBYTECODE=1 python3 .github/autobump/main.py detect --only media-sound/cider

# Run full automation unit test suite (including bash -n for all rendered & smoke scripts)
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s .github/autobump/tests -v

# Run Gentoo QA scan
pkgcheck scan --exit error
```

---

## Optional Secrets & Reusing in Another Overlay

Because `.github/autobump/engine/` contains zero hardcoded overlay or repository names, you can reuse it in another Gentoo overlay by editing `[overlay]`, `[build]`, `[notify]`, and `[packages.*]` in `metadata/autobump.toml`.

All repository secrets are optional unless the corresponding feature is enabled:

| Secret / Variable | Purpose | When Unset |
| :--- | :--- | :--- |
| `DISTFILES_TOKEN` (Secret) | Fine-grained PAT (`Contents: Read and write`) scoped to `overlay.distfiles_repo` for uploading Go/Rust/Zig `${P}-deps.tar.xz` | Required only when uploading vendor tarballs to a separate `distfiles_repo` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (Secrets) | Telegram alerts for configured `notify.telegram_events` | Cleanly no-ops; GitHub Issues still work |
| `MERRY_API_KEY` + `MERRY_MODEL` (all `MERRY_*` as Secrets; plus optional `MERRY_PROVIDER_TYPE`, `MERRY_BASE_URL`, `MERRY_PROVIDER_PROTOCOL`, `MERRY_REASONING_EFFORT`, `MERRY_SERVICE_TIER`, `MERRY_CONTEXT_WINDOW_TOKENS`, `MERRY_ANTHROPIC_*`, `MERRY_VERSION`) | Runs static [`merry`](https://github.com/locez/merry) inside the failed Gentoo `stage3` container (with read-only `/overlay`, `--tmpfs /overlay/.git`, and zero GitHub secrets) to repair broken packages and open a verified Draft PR | Cleanly no-ops; AI repair is skipped. Keep `[ai_repair].enabled = false` for manual `/ai-fix`-only rollout, or set `true` for automatic repairs |
| `AI_REPAIR_CMD`, `AI_REPAIR_API_KEY` (Secrets) | Optional custom host agent CLI override (`{context_file}`, `{prompt_file}`, `{pkg}`, `{repo_root}`, `{trace_file}`) | Falls back to built-in containerized Merry runner |
