# Common Overlay Repair Patterns

## Python (`distutils-r1`, `PYTHON_COMPAT`)
- Place `distutils_enable_tests pytest` **after** `BDEPEND="..."` (or use `BDEPEND+=`) so `dev-python/pytest` is never overwritten.
- Headless Qt tests: export `local -x QT_QPA_PLATFORM=offscreen` in `python_test()`.
- Before building for a new `PYTHON_TARGET`, inspect `/var/db/repos/gentoo/<dep>/` and run `emerge --pretend` to verify every runtime/test dep actually supports that `PYTHON_TARGET`. If a Gentoo main-tree dep lacks it, stop immediately (`outcome: "external_blocker"`).

## Go / Rust / Zig (`*-deps.tar.xz`)
- Offline dependency tarballs live in `distfiles_repo` and require `DISTFILES_TOKEN` (unavailable inside repair containers).
- If a version bump or live ebuild fails because `${P}-deps.tar.xz` is missing/stale or `Cargo.lock`/`go.mod`/`build.zig.zon` drifted, do **not** vendor crates inline unless the package uses `rust-crates`; stop early (`outcome: "external_blocker"`) and recommend `/build-deps` or `main.py build-deps --upload`.

## Prebuilt Binaries (`*-bin`, `.deb`, Electron, ARM64)
- Inspect archive contents (`dpkg-deb -c` / `tar -tf`) before editing `src_install`.
- Verify dynamic libraries with `ldd` (or `.github/smoke/_shared/check-elf.sh`) and keep `QA_PREBUILT="*"` + `RESTRICT="strip mirror"` (or `bindist mirror`).
- For `arm64` failures, verify arch-gated `SRC_URI` (`amd64? (...) arm64? (...)`), `KEYWORDS`, and `arm64` Gentoo binhost dep availability.
