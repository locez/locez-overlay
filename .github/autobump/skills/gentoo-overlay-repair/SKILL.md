---
name: gentoo-overlay-repair
description: Fast triage, decision rules, Portage PYTHON_TARGETS debugging, and verification playbook for autonomous Gentoo overlay CI repairs.
---

# Gentoo Overlay Autonomous Repair Playbook

Use this playbook on every CI repair task to diagnose accurately, avoid wasting build time, and decide cleanly whether to patch or exit.

## 1. Fast Triage Before Heavy Builds

Read the prompt context in this exact order before running `emerge`:
1. **Failure Summary** & **Maintainer Issue Discussion & Hints** (often already states the exact root cause or upstream blocker).
2. **Exact CI Build & Reproduction Parameters** (`atom`, `build_mode`, `USE`, `test`, `live`, `PYTHON_TARGET`, smoke test).
3. **Current Ebuild** & **Logs** (if attached).

Before compiling dependencies, run a quick `--pretend` check (`emerge --pretend --verbose ...`) to inspect:
- Whether the dependency graph is solvable at all.
- Which exact `USE` flags and `PYTHON_TARGETS` Portage selected for the target package (confirm the requested `PYTHON_TARGET` is actually active, not masked or dropped!).

## 2. Classify the Problem & Exit Criteria

Always classify the root cause into one of four outcomes and act decisively:

### A. Fixable Inside Allowed Writable Paths (`<cat>/<pn>/` and `licenses/`)
Examples: missing `DEPEND`/`RDEPEND`/`BDEPEND`, wrong `USE` flag, stale `SRC_URI`/`Manifest`, broken `src_configure`/`src_compile`/`src_install`/`python_test`, missing patch in `files/`, `pkgcheck` QA error.
- Apply the minimal, clean fix strictly inside allowed writable paths.
- Verify build, tests (when `test=true`), smoke test, and `pkgcheck` (if installed).
- Leave the repaired files cleanly on disk (never run `git commit` or `git push`) and summarize root cause, fix, and verification commands.

### B. Already Fixed / Cannot Reproduce on Current Tree
Examples: a `9999` live ebuild or upstream dependency was already fixed since the Issue was opened, so the exact CI `emerge` + `test` + smoke test pass cleanly with **zero changes**.
- Double-check that you truly ran with the **exact** CI parameters (`USE`, `FEATURES="test"`, `PYTHON_TARGET`, and `EPYTHON=python3.XX` for smoke test).
- Once confirmed green with zero edits needed: **STOP immediately and exit cleanly**. Report that the package now builds and passes all tests/smoke tests as-is, so no patch is needed and the Issue can be closed.
- Do **NOT** keep hunting for hypothetical bugs or trying to edit `.github/` CI scripts (they are read-only).

### C. External Blocker Outside Allowed Writable Paths
Examples:
- A Gentoo main-tree package or a **different** overlay package (not in your writable paths) lacks `python3_15` support or has an upstream runtime incompatibility (e.g., `qasync` failing under `python3_15` when your writable path is `app-misc/bilihud`).
- Upstream distfile server outage / 404 / removed release with no valid replacement.
- Prove the blocker concisely with concrete evidence (`emerge --pretend` output, exact traceback, or dependency ebuild inspection).
- Revert any experimental edits in your writable paths, **exit promptly**, and state the exact blocking package/error so the maintainer knows why it cannot be fixed inside `<cat>/<pn>/`.

### D. Read-Only CI / Infrastructure Issues
- `/overlay/.github/` and other packages are read-only by design. If you hit a container/CI bug, note it concisely in your final report without attempting out-of-scope edits.

## 3. Portage & Iteration Speed Tips

- **Inspect `PYTHON_TARGETS` config first** when `PYTHON_TARGET` is set:
  - Check `/etc/portage/package.use/00-python-target`, `/etc/portage/package.use/10-target`, and `/etc/portage/profile/use.stable.mask`.
  - Confirm `emerge --pretend --verbose <atom>` shows the requested `python3_XX` enabled on `<atom>` before starting a long compile.
- **Iterate fast with `ebuild` phases**:
  - Once dependencies are installed via `emerge`, test ebuild/patch edits directly with:
    `ebuild /overlay/<cat>/<pn>/<pf>.ebuild clean unpack prepare configure compile test`
  - Only run a full `emerge` + smoke test for final end-to-end verification.
- **Avoid wasteful `sleep` polling loops**:
  - Prefer running `emerge` / `ebuild` directly in the foreground (or with a generous command timeout) rather than backgrounding and repeatedly calling `sleep`.
- **Running smoke tests for `PYTHON_TARGET`**:
  - Always set `EPYTHON=python3.XX` (e.g., `EPYTHON=python3.15 bash /overlay/.github/smoke/<cat>/<pn>.sh`) so `python3` resolves to the exact target interpreter under test.

## 4. Gentoo Overlay Guardrails

- Unquoted `EAPI=8` and valid GLEP 76 copyright header (`# Copyright YYYY Gentoo Authors` or `YYYY-2026`).
- Keep `Manifest` thin (`DIST` entries with `BLAKE2B` and `SHA512` only) when `SRC_URI` changes.
- **NEVER** leave stray non-Portage files (`.log`, `.bak`, `.sh`, `__pycache__`, notes) inside `<cat>/<pn>/`.
- Never run `git commit` or `git push`.
