---
name: gentoo-overlay-repair
description: Systematic Gentoo overlay triage methodology, packaging-vs-upstream responsibility boundaries, and cheap-first verification workflow for autonomous CI repairs.
---

# Gentoo Overlay Repair Methodology

Approach every CI failure like a senior Gentoo maintainer: **diagnose from cheapest to most expensive**, classify **who owns the defect**, and either apply a clean packaging fix or stop early with an actionable decision report for the maintainer.

Never jump straight into compiling a large dependency tree before walking Layers 0–3.

---

## 1. Five-Layer Diagnostic Funnel (Cheapest -> Most Expensive)

Walk top-down and stop at the **first layer** that explains the failure:

### Layer 0 — Existing Context, Verification Feedback & Maintainer Decisions (0s)
- Read the prompt in order: **Failure Summary** -> **Clean Verification Feedback (Round 2+)** -> **Maintainer Issue Discussion & Hints** -> **Exact CI Build & Reproduction Parameters** -> **Current Ebuild / `metadata.xml` / Smoke Test** -> **Logs**.
- **Round 2+ fast path**: If `## Clean Verification Feedback` is present, your Round 1 edits are STILL on disk under `/overlay`. Jump straight to fixing the exact clean `pkgcheck` or clean `stage3` error reported (e.g., missing `metadata.xml` `<use>` tag, stale `Manifest` hash, undeclared `BDEPEND`/`RDEPEND` that happened to exist in the hot scene) and re-verify. Do NOT redo Layers 0–3 from scratch.
- **Architecture awareness**: Check **Target architecture** (`x64` vs `arm64`) and `uname -m`. For `arm64` failures, inspect arch-specific `SRC_URI`, `KEYWORDS`, `arm64? ( ... )` `RDEPEND`s, `patchelf` rules, and Gentoo ARM64 binhost availability.
- Maintainer comments are authoritative. If a maintainer already identified an external blocker and no newer comment requests a workaround, verify cheaply via Layers 1–3 whether that blocker still holds; if unchanged, **stop early immediately** without running a full build.

### Layer 1 — Metadata, Fetch & QA Layer (seconds, zero compilation)
- **Failure signs**: `pkgcheck` errors (`NonsolvableDeps*`, `UnknownLicense`, `InvalidSlot`, `PythonCompat*`, `BadFilename`), `SRC_URI` 404 / checksum mismatch, `Manifest` drift.
- **Cheap checks**:
  - Inspect `<cat>/<pn>/*.ebuild`, `metadata.xml`, `Manifest`, and `licenses/`.
  - Run `pkgcheck scan --exit error <cat>/<pn>` if available.
  - Probe upstream URLs lightly (`curl -sI`) or inspect Gentoo tree metadata directly under `/var/db/repos/gentoo/<dep>/` (slots, `IUSE`, `KEYWORDS`, `PYTHON_COMPAT`).
- **Decision**:
  - Fixable metadata/QA/license/Manifest/URI rename error -> **fix directly**.
  - Upstream removed the release/distfile or Gentoo main tree does not yet support the requested `PYTHON_COMPAT`/arch -> **stop early & report** with exact file/version evidence.

### Layer 2 — Dependency Graph & USE Resolution Layer (seconds, zero compilation)
- **Failure signs**: unsolvable dependencies, slot conflicts, missing USE flag on a dependency, circular deps, unsatisfied `PYTHON_TARGETS`.
- **Cheap checks**:
  - Run `emerge --pretend --verbose ... <atom>` and inspect `/etc/portage/package.use/*` and `/etc/portage/profile/use.stable.mask`.
  - Confirm the target atom actually has the requested `USE` and `PYTHON_TARGETS` active before building anything.
  - Read the blocking dependency's ebuild directly in `/var/db/repos/gentoo/<cat>/<dep>/` or `/overlay/<cat>/<dep>/` to check its real `IUSE`, `SLOT`, `PYTHON_COMPAT`, and version.
- **Decision**:
  - Wrong/missing `*DEPEND`, USE requirement, sub-slot `:=`, or `[${PYTHON_USEDEP}]` in **this** ebuild -> **fix this ebuild** and re-verify with `emerge --pretend`.
  - Upstream now requires a **brand-new dependency package** absent from both `gentoo` and this overlay -> **stop early & report** (cannot create new packages outside `<cat>/<pn>/`; name the missing atom and upstream).
  - Dependency exists in `gentoo` or another overlay package, but lacks the required version / USE / `PYTHON_TARGET` -> **stop early & report** the exact blocking atom & version (if it lives in this overlay, recommend fixing that package first).

### Layer 3 — Upstream Build-System & Packaging Contract Layer (seconds, unpack/inspect BEFORE compiling)
- **Failure signs**: `unpack`, `prepare`, `configure`, `compile`, or `install` fails after a version bump or upstream drift on a `9999` live ebuild.
- **Cheap checks (do NOT compile 200 dependencies first!)**:
  - Unpack the source (`ebuild /overlay/<cat>/<pn>/<pf>.ebuild clean unpack`) or inspect upstream build declarations directly, then diff them against the ebuild:
    - **Python**: `pyproject.toml` (PEP517 backend changes e.g. `uv_build`/`hatchling`/`scikit-build-core`, new runtime/test deps, `requires-python`, pytest plugins).
    - **C/C++**: `CMakeLists.txt` / `meson.build` (renamed options, new system library/header deps, install layout or soname changes).
    - **Go / Rust / Zig**: `go.mod`, `Cargo.toml`/`Cargo.lock`, `build.zig.zon`, `.gitmodules`, minimum toolchain versions (`go`, `RUST_MIN_VER`, `ZIG_SLOT`). Note: offline `${P}-deps.tar.xz` tarballs are hosted in `distfiles_repo` and cannot be uploaded from inside this container — if the tarball is missing or stale, stop and tell the maintainer to regenerate it via `/build-deps` or `main.py build-deps --upload`.
    - **Prebuilt binaries (`*-bin`, `.deb`, AppImage)**: unpack archive and inspect file paths, `.desktop`/icon locations, wrapper paths, and `ldd` / dynamic library deps (`RDEPEND`, `QA_PREBUILT`).
    - **Kernel sources (`sys-kernel/*`)**: inspect failed patch hunks against the new kernel version, Kconfig changes, and respect the ZFS retention guard (`keep-last-zfs-compatible`).
    - **Carried `files/` patches**: check whether an existing patch was already merged upstream or only needs a clean hunk refresh.
- **Decision**:
  - Upstream changed build backend, flags, install paths, minimum toolchain, or added deps already present in Gentoo -> **packaging adaptation: fix the ebuild**.
  - Upstream requires a toolchain/library version not yet in Gentoo, or needs an out-of-container `*-deps.tar.xz` rebuild -> **stop early & report** the exact requirement.

### Layer 4 — Compilation, Runtime & Test Layer (`src_compile`, `src_test`, smoke test)
- Only enter heavy compilation after Layers 1–3 are clean and `emerge --pretend` confirms the exact CI `USE` and `PYTHON_TARGETS`.
- When `src_compile`, `src_test`, or `.github/smoke/<cat>/<pn>.sh` fails, read the exact error/traceback and classify root cause ownership using Section 2 before writing any patch.

---

## 2. Responsibility & Packaging Boundaries

### Belongs to the Packaging Layer (Fix Here)
- Ebuild metadata & deps: `BDEPEND`, `DEPEND`, `RDEPEND`, `PDEPEND`, sub-slots `:=`, `IUSE`, `REQUIRED_USE`, `PYTHON_COMPAT`, `KEYWORDS`, `LICENSE`, `metadata.xml`, `licenses/`.
- Build/install/test plumbing: `DISTUTILS_USE_PEP517`, `DISTUTILS_ARGS`, `mycmakeargs`, `emesonargs`, `src_install` layout/wrappers/symlinks/icons, headless CI test setup (`QT_QPA_PLATFORM=offscreen`, `virtx`, `xdg_environment_reset`), missing `test? ( ... )` `BDEPEND` or `EPYTEST_PLUGINS`, isolating network-only tests when sandboxed.
- `SRC_URI` and thin `Manifest` (`DIST` entries with `BLAKE2B` + `SHA512` only).
- Minimal, clean upstream backport patches in `files/` **for fixed-version release ebuilds** (prefer linking an upstream commit/PR for compiler/runtime compatibility fixes).
- **Retire obsolete local stopgap patches first**: Whenever `src_prepare` fails on a bumped version and the ebuild carries a local `files/*.patch` marked `Upstream-Status: Pending` / stopgap (e.g., an earlier version's preimage/adapt patch), **first test removing that local patch and its `eapply`/`PATCHES` entry** to see if upstream has already fixed or rebased it — never stack a new workaround on top of an obsolete local patch, and delete unused files from `files/` once no ebuild references them.
- **Package smoke test (`.github/smoke/<cat>/<pn>.sh`)**: When this file is listed in **Allowed writable paths**, you may update it ONLY if upstream legitimately changed a CLI flag, output format, or installed path and the package itself works properly. Never delete or weaken assertions just to hide a broken binary/library.
- **Weekly `9999` live & `dep-resolve` failures**: For `weekly-live`, adapt the `9999` ebuild to upstream build-system/dependency changes (new CMake/Meson/PEP517 options or deps already in Gentoo), but never carry invasive application source patches in `files/` for `9999`. For `weekly-health` (`dep-resolve`), fix stale/removed/renamed atoms, slot operators, or USE constraints in the overlay ebuild.

### Outside the Packaging Layer (Stop & Escalate to Maintainer)
Unless a **newer maintainer comment explicitly instructs an override**, do **NOT**:
1. **Work around another package's bug inside this package**: Never monkey-patch or inject compatibility shims into package A to mask a runtime/API defect in dependency library B. Report dependency B (version + traceback); if B is in this overlay, recommend repairing B directly.
2. **Carry invasive source/feature patches on `9999` live ebuilds**: `9999` tracks upstream HEAD and drifts continuously; report upstream code bugs instead of forking application logic in `files/`.
3. **Fabricate green tests by disabling/deleting failing tests**: Never deselect or delete failing tests just to make CI pass (unless explicitly approved by the maintainer, or the test fails strictly because of headless/offline Gentoo sandbox restrictions).
4. **Modify read-only / out-of-scope paths**: `.github/` and other packages are read-only by design; note CI/infra bugs concisely in your report without attempting out-of-scope edits.

### Already Passing / Non-Reproducible
- If the exact CI reproduction (`emerge` + `test` + smoke test with exact `USE` / `PYTHON_TARGET` / `EPYTHON`) passes cleanly with zero edits, **stop immediately** and report that the issue is already resolved upstream and ready to close.

### Explicit Maintainer Override
- If a maintainer explicitly specifies a temporary workaround in a newer Issue comment (e.g. `/ai-fix <explicit directive>`), follow that directive while staying strictly within allowed writable paths.

---

## 3. Execution & Iteration Discipline

- **Inspect before compiling**: Use `grep` on `/var/db/repos/gentoo/` and `/overlay/`, `emerge --pretend`, `ci-tool pkgcheck`, and `ebuild ... unpack` to answer questions in seconds instead of waiting on full builds.
- **Check `/var/cache/distfiles` and `Log: patch_rejects` first**: Failed `stage3` builds preserve already-downloaded distfiles in `/var/cache/distfiles` and capture exact `*.rej` hunks + target source context in `patch_rejects` (plus the unpacked source tree under `/var/tmp/portage/` in hot scenes) — do NOT re-download tarballs already present on disk!
- **Iterate fast, then verify isomorphically**: Test edits with `ebuild /overlay/<cat>/<pn>/<pf>.ebuild clean unpack prepare configure compile test`; once clean, run `ci-tool pkgcheck && ci-tool verify` (dynamically renders & runs the exact CI build matrix including all `use_sets`, `check_kconfig`, `EPYTHON`, and smoke test).
- **Never waste time restoring ephemeral container state**: Everything outside the writable `/overlay` bind-mounts disappears on container exit — do NOT re-emerge an earlier USE set just to leave the container in a specific state.
- **Avoid `sleep` polling loops**: Run `emerge` / `ebuild` directly in the foreground with a generous command timeout instead of backgrounding and calling `sleep` repeatedly.
- **Clean workspace hygiene**: Unquoted `EAPI=8`, valid GLEP 76 copyright header, zero stray non-Portage files inside `<cat>/<pn>/`, never run `git commit` or `git push`.
- **Domain reference guides** (load only when relevant):
  - `references/kernel-patches.md` — `sys-kernel/*` patch drift, ZFS retention guard, `check_kconfig`, and single-`.o` compile-checking modified C files.
  - `references/common-patterns.md` — Python `PYTHON_COMPAT`/headless Qt, Go/Rust/Zig offline `*-deps.tar.xz`, and prebuilt binary (`*-bin`/ARM64) checklists.

---

## 4. Structured Verdict (`ci-tool verdict`) & Final Report

Before exiting, ALWAYS record a validated structured verdict via `ci-tool verdict` (writes `/repair-verdict.json`, used verbatim in Draft PR bodies, Issue comments, and Round 2 handoff without truncation):

```bash
ci-tool verdict \
  --outcome patched \
  --layer L3 \
  --confidence high \
  --root-cause "One-paragraph evidence-backed root cause." \
  --change "path/to/file: concise description" \
  --verify "ci-tool pkgcheck -> exit 0" \
  --verify "ci-tool verify -> exit 0" \
  --risk "Optional review focus, e.g. local files/ patch to drop once upstream updates"
```

Valid `--outcome` values: `patched`, `external_blocker`, `upstream_bug`, `missing_dep`, `already_passes`, `infra_error`.

Also print a brief human-readable summary as your final assistant message (posted as fallback if `ci-tool verdict` was not run).
