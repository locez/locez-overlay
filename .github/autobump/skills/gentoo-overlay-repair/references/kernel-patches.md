# Kernel Sources Repair Reference (`sys-kernel/*`)

1. **Use preserved distfiles & reject context**: Check `/var/cache/distfiles`, `Log: patch_rejects`, and `/var/tmp/portage/*/*/work` before downloading anything. If testing multiple scheduler variants from scratch, extract once and copy with `cp -al` (hardlinks, <1s) instead of re-running `tar -xf`.
2. **ZFS retention guard (`keep-last-zfs-compatible`)**: Check `MODULES_KERNEL_MAX` in `/var/db/repos/gentoo/sys-fs/zfs/zfs-*.ebuild` (stable `amd64`). Never delete the last ZFS-compatible kernel ebuild when bumping a `!zfs` series.
3. **Minimal local adaptation patches (`files/`) & retirement**:
   - **Retire first on bump conflict**: If a new kernel version fails `src_prepare` while the ebuild still applies an older `files/*-adapt.patch` (`Upstream-Status: Pending`), first test removing that stopgap patch and its `eapply` line — once CachyOS/XanMod rebases upstream, the old preimage adapt patch causes a reverse reject and must be deleted (also delete the patch file from `files/` if no remaining ebuild references it).
   - Include a standard patch header (`Upstream-Status: Backport/Pending`, target upstream repo/issue, and removal condition).
   - Scope scheduler-specific adapt patches strictly inside the matching `if use bore` / `elif use prjc` branch in the ebuild.
   - Guard unreferenced helpers with `__maybe_unused` (and `#ifndef CONFIG_SCHED_ALT` if touching `task_struct` fair-scheduler fields) so neither `CONFIG_SCHED_ALT=y` nor `=n` trips `-Wunused-function` or missing-member errors.
4. **Compile-check modified C files (mandatory when adding/editing C patches in `files/`)**:
   - `make defconfig` only checks Kconfig syntax — it does **NOT** compile C code!
   - After `ci-tool verify` installs `/usr/src/linux-*`, compile each `.c` file touched by your patch into its `.o` target (takes ~10–20s):
     ```bash
     KDIR=$(ls -dt /usr/src/linux-* | head -n1)
     make -C "${KDIR}" O=/tmp/kobj defconfig
     make -C "${KDIR}" O=/tmp/kobj -j"$(nproc)" prepare
     make -C "${KDIR}" O=/tmp/kobj -j"$(nproc)" kernel/sched/syscalls.o
     rm -rf /tmp/kobj
     ```
   - Record the `.o` compile-check command & exit status via `ci-tool verdict --verify ...`.
