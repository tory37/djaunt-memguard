# Djaunt MemGuard for Linux

Early warning and safe relief for memory exhaustion, so a frozen desktop stops
being the first notice you get.

Needs Python 3.9 or newer, systemd, and cgroup v2. No packages, no build step.
Written and tested on Fedora 44, kernel 7.2, GNOME 50.

## Why Linux needs its own version

macOS grows its swap file and then shows a dialog. A Linux desktop usually has
a small fixed swap (here, 8 GB of zram, which itself lives in RAM). When that
machine runs short, the kernel evicts pages it needs again at once, and
everything stalls. Often nothing is OOM-killed.

The case this was built for, on 2026-12-12 with 15.3 GB of RAM: a Gradle build
started with 1.0 GB available (about 6.1%), and 40 seconds later the desktop
was unusable.

## Signals

| Signal | Source |
| --- | --- |
| **Available memory**, as % of RAM | `MemAvailable` in `/proc/meminfo` |
| Stalls: share of time tasks wait for memory | `/proc/pressure/memory` (PSI), `some` and `full`, 10 s average |
| Swap free, and swap growth over about 30 s | `/proc/meminfo` |
| RAM that zram itself uses (reported, sets no tier) | `/sys/block/zram*/mm_stat` |

`MemAvailable` is the primary signal. The macOS free figure counts
compressible pages as free; this one does not.

A kernel without PSI, swap, or zram drops only those rows.

## Tiers

| Tier | Enters when any holds |
| --- | --- |
| WARN | available ≤ 12%, `some` ≥ 10%, or swap growing ≥ 1.0 GB/min |
| CRITICAL | available ≤ 7%, `full` ≥ 10%, or swap free ≤ 10% while available ≤ 15% |

**The 7% line rests on one incident**, and swap use at that moment was not
recorded. The other numbers are starting points. Expect to tune them.

The daemon samples every 5 seconds. A kernel PSI trigger wakes it early when
tasks stall for 200 ms within 2 s. It escalates after 2 consecutive samples,
and takes the second one a second after the first. It de-escalates after 5
calm minutes.

A container that hits its own memory limit also stalls, so it can raise the
PSI signals while the machine has room.

## Alerts

Alerts use `notify-send`. Each one replaces the last, names the biggest owner,
and says what to do about it. They repeat every 10 minutes while the tier holds.

- WARN has normal urgency.
- CRITICAL has critical urgency, which stays on screen on GNOME. When idle tabs
  could be freed, it has a button that runs `reclaim --safe`.

## Measure: RssAnon + VmSwap

Memory per process is `RssAnon + VmSwap` from `/proc/<pid>/status`: private
pages in RAM plus private pages in swap.

RSS is not used. It counts a shared page once per process, so 32 postgres
processes sharing one buffer pool look 32 times as heavy as they are.

Blind spots: GPU memory and shared memory (tmpfs, shared buffers, the surfaces
browsers share with the compositor) belong to no process here. Pages still
shared after a fork count once per process.

## Owners

Each process goes to the first owner that matches:

1. The nearest `claude` session above it, with its MCP servers and Bash calls.
2. Gradle and Kotlin daemons, and what they start.
3. Orphaned editor extension servers.
4. Docker and Podman containers, and their daemons.
5. Work in a terminal, charged to the app that hosts it.
6. The desktop app, from its systemd scope. VS Code spans two scopes, which are merged.
7. Its own name.

A Gradle daemon outlives the build that started it. It leaves the claude
session, stays in VS Code's scope, and keeps gigabytes. That is why it has its
own row. While the build still runs, the daemon can belong to the session, and
the finding then names the session. `./gradlew --stop` stops daemons of that
project's Gradle version.

## Safety

- **The daemon never terminates anything.** A reclaim is always your command or
  your click.
- Each target is checked again at the moment of the signal, through a pidfd and
  its start time. A PID that now belongs to another process is refused.
- Only your own renderer processes can be candidates, only over 100 MB, and
  only when they used at most 5% of a core over about a second.
- Anything under a shell, terminal, or claude session is protected. So are
  containers, extension processes, and utility processes.

`SAFE` is a browser tab. `RISKY` is an app window (VS Code, Discord, Slack).
`reclaim --safe` never touches `RISKY`.

What a reclaimed tab does, from the browsers' source code (not tested by
ending live tabs):

| Browser | What you see |
| --- | --- |
| Firefox, background tab | it reloads when you select it |
| Firefox, the selected tab of a window | a "tab crashed" page with a restore button |
| Chrome family | an "Aw, Snap!" page with a reload button |

Text you typed into a page and did not submit can be lost. One process can
serve several tabs. Firefox marks tabs that are on screen or playing media, and
those are protected. Chrome gives no such mark, so an idle Chrome tab can be
taken while you look at it.

An app window may go blank or show a crash message, and can lose unsaved input.

## Relief

`djt-memguard relief` asks the kernel to move idle apps' private memory into
swap (`memory.reclaim` with `swappiness=max`). It ends nothing.

- It covers only your own app scopes that are idle, at most half of each app's
  private memory. It never covers GNOME Shell or the session slice.
- With zram this frees less than it moves, since the compressed copy stays in RAM.
- It does nothing when swap is at most 25% free.
- The daemon runs it on its own only with `ENABLE_RELIEF=1`.

## Thrash guard (opt-in)

```bash
djt-memguard install-thrash-guard     # shows what it does, asks, then uses sudo
djt-memguard uninstall-thrash-guard
```

This sets `/sys/kernel/mm/lru_gen/min_ttl_ms` to 1000 through a tmpfiles.d
rule, so it holds across reboots. The kernel then keeps memory used in the last
second. When that no longer fits, **the kernel OOM-kills a process instead of
freezing**. The kernel picks which one, and unsaved work in it is lost.

`djt-memguard status` shows whether it is on.

## Install

From the repo root:

```bash
./bin/djt-memguard install
```

This writes and starts the user service `djaunt-memguard.service`, and links
`~/.local/bin/djt-memguard` unless something else already has that name.
`uninstall` removes both. State and logs stay.

The service sits in `session.slice`. Where the distribution reserves memory for
the session (Fedora: 250 MB), that helps keep the daemon in RAM. The daemon also
tries `mlockall`, which fails harmlessly under the usual 8 MB limit. The log
says which happened.

## Commands

```
djt-memguard status             current tier and all metrics
djt-memguard top                what is reclaimable, and what is protected
djt-memguard culprits           memory by owner and what to do
djt-memguard relief             compress idle background apps into swap
djt-memguard reclaim <pid>      terminate one idle renderer, re-checked first
djt-memguard reclaim --safe [--dry-run] [gb]
                                reclaim SAFE candidates until ~gb is freed (default: back over warn)
djt-memguard pause [minutes]    silence relief and alerts
djt-memguard resume             cancel a pause
djt-memguard log [lines]        recent activity
djt-memguard json               current state as JSON
djt-memguard uninstall          stop and remove the service and the link
```

`status` and `json` read the daemon's tier and never change it.

## State

`~/.djaunt/memguard/` holds `state.json`, `memguard.log`, your `config.env`
overrides, and `incidents/`: a snapshot of owners and processes at each
escalation, newest 40 kept. Restart the service after you change `config.env`.

`state.json` uses the macOS keys where they make sense. `free_pct` is
`MemAvailable`, and `compressor_gb` is the RAM zram uses.

## Tests

```bash
./linux/tests/run.sh
```

Standard library only, against made-up `/proc` trees.

## Layout

```
bin/djt-memguard         CLI
bin/djt-memguardd        daemon
memguard/probe.py        memory sampling
memguard/tier.py         thresholds and hysteresis
memguard/processes.py    process table
memguard/identity.py     what a process is: shell, session, container, app
memguard/owners.py       who owns each process
memguard/culprits.py     findings and advice
memguard/candidates.py   protection and candidate rules
memguard/reclaim.py      targets and the guarded signal
memguard/relief.py       memory.reclaim
memguard/survey.py       one pass over all of the above
memguard/state.py        state file, log, pause, incidents
memguard/notify.py       alerts
memguard/daemon.py       main loop
memguard/memlock.py      mlockall
memguard/service.py      install, uninstall, thrash guard
config.env               thresholds
```
