# Djaunt MemGuard

Early warning and safe relief for memory exhaustion, so the macOS "your system
has run out of application memory" dialog, or a frozen Linux desktop, stops
being the first notice you get.

Site: https://tory37.github.io/djaunt-memguard/

## Platforms

| Folder | Platform | Status |
| --- | --- | --- |
| [`mac/`](mac/) | macOS | supported: launch agent, CLI, native menu bar app |
| [`linux/`](linux/) | Linux (systemd, cgroup v2) | supported: user service, CLI, desktop alerts |

Each platform lives in its own top-level folder with its own probe, tiers, and
UI. The approach carries over between operating systems; the signals do not.

`bin/djt-memguard` runs the CLI for the platform you are on. The commands are
the same on both, plus `stop` and `report` on Linux.

On macOS, only your click or command ends a process. On Linux there is one
exception: at the brink of a lock-up, MemGuard stops one thing and tells you
what and why. See [`linux/README.md`](linux/README.md#last-resort-stop).

## Layout

```
bin/     djt-memguard, which picks the platform
mac/     macOS source, install steps, and docs (start with mac/README.md)
linux/   Linux source, install steps, and docs (start with linux/README.md)
docs/    GitHub Pages site
```
