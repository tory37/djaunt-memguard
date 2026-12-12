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
| WARN | available ≤ 20%, `some` ≥ 10%, or swap growing ≥ 1.0 GB/min |
| CRITICAL | available ≤ 7%, `full` ≥ 10%, or swap free ≤ 10% while available ≤ 15% |

**The 7% line rests on one incident**, and swap use at that moment was not
recorded. The other numbers are starting points. Expect to tune them.

WARN is early on purpose, so you have time to choose what to stop.

The daemon samples every 5 seconds, and every second while CRITICAL. A kernel
PSI trigger wakes it early when tasks stall for 200 ms within 2 s. It escalates
after 2 consecutive samples, and takes the second one a second after the first.
It de-escalates after 5 calm minutes.

A container that hits its own memory limit also stalls, so it can raise the
PSI signals while the machine has room.

## Alerts and choices

Alerts use `notify-send`. Each tier alert names the biggest owner and closes
the one before it. Both tiers carry up to three buttons, each only when it
applies:

| Button | What a click does |
| --- | --- |
| `Stop Gradle (4.1 GB)` or `Stop next-server (7.3 GB)` | stops the biggest restartable thing, from 300 MB up |
| `Free idle tabs (1.1 GB)` | runs `reclaim --safe` |
| `Show everything` | opens a report of owners, findings, and what you can stop |

`build running` in the label means a Gradle client is waiting or the daemon is
busy. A click stops only the exact processes the alert named. If a build
started after the alert, the click stops nothing and says so.

- WARN has normal urgency. Its banner fades, but it stays in GNOME's
  notification list with its buttons.
- WARN interrupts again only after 30 minutes, or once available memory is 3
  points lower than at the last banner. A return to WARN in between is silent.
- CRITICAL has critical urgency, which stays on screen on GNOME. It repeats
  every 10 minutes.

When the kernel itself OOM-kills something, an alert says that Linux did it,
not MemGuard, and names the process. A container that hit its own limit is
reported as that, at most once per 10 minutes.

## Last-resort stop

**At the brink of a lock-up, the daemon ends one thing on its own and tells you
what and why.** This is the only case where it ends anything without your
command or click. It is on by default. `ENABLE_EMERGENCY_STOP=0` turns it off.

It acts when one of these holds for 2 samples in a row, a second apart:

1. Available memory is at most 5%, **and** everything was stalled on memory for
   at least 30% of the last 2 seconds or so. Needs PSI.
2. Available memory is at most 2%, **and** swap is at most 5% free, or there is none.

Both rules look at the whole machine's memory. A container that stalls at its
own limit while the machine has room never triggers it. The numbers are
starting points and have not met a real lock-up yet.

What it ends, in order:

1. The largest of these, from 300 MB up: the Gradle and Kotlin daemons
   together; one job from a terminal or claude session (a dev server, build,
   script, or MCP server, with everything it started); idle background browser
   tabs. A dev server left behind by a closed terminal counts as a job.
2. Only when none of those is large enough: your largest desktop app. Apps that
   hold unsaved work go last. An editor that hosts terminals loses only its
   language servers, never its windows or terminals.

It never ends:

- the desktop: GNOME Shell, Xwayland, anything in `session.slice`, audio, D-Bus,
  portals, keyrings, systemd, background services
- claude sessions, shells, terminals, tmux, SSH, and terminal editors
- anything that a terminal or claude session runs under, such as VS Code's main
  process and its pty host
- containers, other users' processes, and MemGuard

It sends SIGTERM, then SIGKILL after 2 seconds to what is left. An app gets
SIGTERM on its main process only, so it can close itself. Then it waits 5
seconds and needs 2 new bad samples before it ends anything else.

You then get a critical alert titled, for example, "Stopped Gradle so your
machine wouldn't lock up". It stays until you dismiss it, no later alert
replaces it, and delivery is retried until it works. The stop is also in the
log, in `status`, in `state.json`, and as an incident snapshot.

**It stays on while alerts are paused.**

How it can pick badly:

- A large job in a terminal may hold work that exists only in memory, such as a
  Python session, a notebook kernel, or a long data run. It counts as a job.
- A desktop app other than a browser or VS Code, started from a terminal, also
  counts as a job.
- The largest thing is not always the thing that is growing.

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

- **The daemon ends something on its own only as the last-resort stop above.**
  Every other stop or reclaim is your command or your click.
- Each target is checked again at the moment of the signal, through a pidfd and
  its start time. A PID that now belongs to another process is refused.
- `stop` refuses everything on the never-list above.

`reclaim` is narrower than `stop`. It takes only your own renderer processes,
over 100 MB, that used at most 5% of a core over about a second. Anything under
a shell, terminal, or claude session is out of its reach. So are containers,
extension processes, and utility processes.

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

## Thrash guard (optional backstop)

The last-resort stop does not need this. It is a second line of defense inside
the kernel, for the case where memory fills faster than the daemon can act.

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
djt-memguard stop               what you can stop, and what the last resort would pick; ends nothing
djt-memguard stop gradle [--dry-run]
                                stop the Gradle and Kotlin daemons, and any build they run
djt-memguard stop <pid> [--dry-run]
                                stop one process and what it started
djt-memguard report [--open]    write the full picture to a file, and open it
djt-memguard relief             compress idle background apps into swap
djt-memguard reclaim <pid>      terminate one idle renderer, re-checked first
djt-memguard reclaim --safe [--dry-run] [gb]
                                reclaim SAFE candidates until ~gb is freed (default: back over warn)
djt-memguard pause [minutes]    silence relief and alerts; the last-resort stop stays on
djt-memguard resume             cancel a pause
djt-memguard log [lines]        recent activity
djt-memguard json               current state as JSON
djt-memguard uninstall          stop and remove the service and the link
```

`status` and `json` read the daemon's tier and never change it.

## State

`~/.djaunt/memguard/` holds `state.json`, `memguard.log`, `report.txt`,
`last-emergency.json`, your `config.env` overrides, and `incidents/`: a snapshot
of owners and processes at each escalation and last-resort stop, newest 40 kept. Restart the service after you change `config.env`.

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
memguard/jobs.py         which terminal or claude job a process belongs to
memguard/stop_rules.py   the never-list
memguard/targets.py      what can be stopped as one, and in which order
memguard/stopping.py     SIGTERM, then SIGKILL, through pidfds
memguard/emergency.py    the last-resort stop
memguard/kernel_kills.py the kernel's own OOM kills
memguard/alerts.py       alert texts and buttons
memguard/reclaim.py      targets and the guarded signal
memguard/relief.py       memory.reclaim
memguard/survey.py       one pass over all of the above
memguard/state.py        state file, log, pause, incidents
memguard/notify.py       alert delivery
memguard/daemon.py       main loop
memguard/memlock.py      mlockall
memguard/service.py      install, uninstall, thrash guard
config.env               thresholds
```
