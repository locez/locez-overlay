# locez-overlay

> I come back to Gentoo!!

## Usage

Via `eselect repository`:

```bash
eselect repository add locez git https://github.com/locez/locez-overlay.git
emaint sync -r locez
```

Or `/etc/portage/repos.conf/locez.conf`:

```ini
[locez]
location = /var/db/repos/locez
sync-type = git
sync-uri = https://github.com/locez/locez-overlay.git
auto-sync = yes
```

```bash
emaint sync -r locez
```

## Automation & CI

Package bumps, `PYTHON_COMPAT` syncs, multi-arch Gentoo `stage3` build/smoke tests, and `/build-deps` offline dependency bundling are automated declaratively via [`metadata/autobump.toml`](metadata/autobump.toml).

See [`.github/autobump/README.md`](.github/autobump/README.md) for the full architecture, trigger schedules, pipeline flow, and contributor guide.
