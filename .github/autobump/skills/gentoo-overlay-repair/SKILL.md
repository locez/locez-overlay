---
name: gentoo-overlay-repair
description: Fast triage, hard Gentoo packaging boundaries, early-stop rules, and Portage verification playbook for autonomous Gentoo overlay CI repairs.
---

# Gentoo Overlay Autonomous Repair Playbook

Use this playbook on every CI repair task to triage cheaply, respect Gentoo packaging boundaries, and either deliver a clean packaging fix or stop early with an actionable report for the maintainer.

## 1. Cheap Triage & Early-Stop First (Before Heavy Builds)

Read the prompt context in this exact order **before** running `emerge`:
1. **Failure Summary** & **Maintainer Issue Discussion & Hints** (authoritative human/bot context — read every comment carefully!).
2. **Exact CI Build & Reproduction Parameters** (`atom`, `build_mode`, `USE`, `test`, `live`, `PYTHON_TARGET`, smoke test).
3. **Current Ebuild** & **Logs** (if attached).

**Check cheaply before compiling heavy dependencies:**
- If Maintainer Issue comments already state an **external blocker** (e.g. "Waiting for upstream `qasync` 0.28.0 to release a Python 3.15 fix") and **no newer maintainer comment explicitly asks for a workaround**:
  - First verify cheaply (inspect `/overlay/<blocking-pkg>/`, `/var/db/repos/gentoo/<blocking-pkg>/`, `emerge --pretend --verbose <atom>`, or upstream version/metadata) whether the blocking condition is **still unchanged**.
  - If the blocker is still unchanged and cannot be fixed inside your allowed writable paths: **STOP EARLY immediately** (do NOT spend 30-60 minutes compiling PyQt6/Qt/Rust/etc. just to re-confirm a known external blocker!). Write a clear report for the maintainer and exit cleanly with zero edits.
- Run `emerge --pretend --verbose ...` before any real `emerge` to verify dependency solvability and confirm the requested `USE` / `PYTHON_TARGETS` (e.g. `python3_15`) are actually active on the target atom.

## 2. Hard Gentoo Packaging Boundaries (MUST OBEY)

Unless a **newer maintainer comment explicitly instructs you to override a rule**, stay strictly within clean Gentoo packaging fixes:

### Allowed Fixes (Packaging Layer)
- Ebuild metadata & dependencies (`DEPEND`, `RDEPEND`, `BDEPEND`, `PDEPEND`, sub-slots `:=`, `IUSE`, `REQUIRED_USE`, `PYTHON_COMPAT`).
- Build/install/test environment plumbing (`src_configure`, `src_compile`, `src_install`, `python_test`, e.g. `QT_QPA_PLATFORM=offscreen`, `EPYTEST_PLUGINS`, `DISTUTILS_ARGS`, `mycmakeargs`, `emesonargs`).
- Updating `SRC_URI`, thin `Manifest` (`DIST` entries with `BLAKE2B` + `SHA512`), `metadata.xml`, or custom `licenses/`.
- Small, clean, well-scoped upstream backport patches in `files/` **only for fixed-version release ebuilds** (e.g. cherry-picking an upstream build fix for a new compiler/Python/library version).

### Forbidden Hacks (STOP & Escalate to Maintainer Instead!)
1. **NO cross-package monkey-patches**: Never patch package A to monkey-patch a runtime bug inside dependency B (e.g. patching `app-misc/bilihud` to monkey-patch `qasync.QEventLoop`). If B is in this overlay, tell the maintainer to fix B directly (e.g. run `/ai-fix` on `dev-python/qasync`); if B is upstream/main-tree, report it as an external blocker.
2. **NO invasive source patches on `9999` live ebuilds**: `9999` tracks upstream HEAD and shifts constantly; do not add custom feature/workaround `files/*.patch` onto `9999` ebuilds unless the maintainer explicitly asks for one.
3. **NO test-gutting to force green**: Never delete, comment out, or skip failing tests (`-k "not ..."` / `EPYTEST_DESELECT`) just to make `emerge` pass — unless the maintainer explicitly approves skipping that test in an Issue comment, or the test fails purely due to missing headless CI plumbing (like `QT_QPA_PLATFORM=offscreen` or a missing `test? ( ... )` BDEPEND).
4. **NO out-of-scope edits**: Never attempt to edit `.github/` or other packages outside your allowed writable paths.

## 3. Four Outcomes & Clean Exit Criteria

Classify the task into one of four outcomes and act decisively:

- **A. Clean Packaging Fix (`patched`)**: Fix inside allowed writable paths -> verify with `emerge` + tests (if `test=true`) + smoke test + `pkgcheck` (if installed) -> leave files cleanly on disk (never run `git commit`/`git push`).
- **B. Already Fixed / Cannot Reproduce (`no_changes`)**: Exact CI `emerge` + `test` + smoke test (with exact `USE` / `PYTHON_TARGET` / `EPYTHON`) pass cleanly with zero edits -> **STOP immediately**, leave workspace untouched, and report that the issue can be closed.
- **C. External Blocker or Out-of-Boundary Hack Required (`no_changes`)**: Root cause lives in another package/upstream, or fixing it inside `<cat>/<pn>/` would violate Section 2 -> revert any experimental edits, **STOP promptly**, explain the exact blocker, and list concrete options so the maintainer can reply with `/ai-fix <decision>` if they want an override.
- **D. Read-Only CI / Infra Bug (`no_changes`)**: Note the CI/container issue clearly in your final report without editing read-only paths.

## 4. Portage & Iteration Speed Tips

- **Inspect `PYTHON_TARGETS` first** when `PYTHON_TARGET` is set (`/etc/portage/package.use/00-python-target`, `10-target`, `/etc/portage/profile/use.stable.mask`) and verify `emerge --pretend --verbose <atom>` shows the target `python3_XX` enabled.
- **Iterate fast with `ebuild` phases**: Once dependencies are installed via `emerge`, test edits with `ebuild /overlay/<cat>/<pn>/<pf>.ebuild clean unpack prepare configure compile test` before doing a final `emerge` + smoke test.
- **Avoid `sleep` polling loops**: Prefer foreground commands with generous timeouts rather than backgrounding and calling `sleep`.
- **Smoke test with `EPYTHON`**: When `PYTHON_TARGET` is set, run `EPYTHON=python3.XX bash /overlay/.github/smoke/<cat>/<pn>.sh`.

## 5. Final Report Format (Posted Directly to the GitHub Issue)

Your **final message** after all tool calls will be posted directly onto the GitHub Issue for the maintainer to review and decide next steps. Keep it concise, factual, and structured:
- **Outcome**: `Patched` / `No changes (external blocker)` / `No changes (already passes)` / `No changes (needs maintainer decision)`
- **Diagnosis**: Concise root cause with key evidence (package versions, exact error, or verification result).
- **Action / Options**: What was changed & verified (if patched), OR clear options for the maintainer (e.g. wait for upstream, fix `<other/pkg>`, or reply `/ai-fix <explicit instruction>` to override).
