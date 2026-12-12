"""Builds throwaway /proc and /sys trees, so no test depends on the machine it runs on."""
import os
import shutil
import tempfile

from memguard.config import load_config
from memguard.processes import CLOCK_TICKS_PER_SECOND, ProcessScanner

OWN_UID = 1000
UPTIME_SECONDS = 1_000_000
SYSTEMD_USER_PID = 50
TOTAL_KB = 16_018_988
PTS_0 = 34816

USER_MANAGER = "/user.slice/user-1000.slice/user@1000.service"
APP_SLICE = f"{USER_MANAGER}/app.slice"
VSCODE_LAUNCHER_SCOPE = f"{APP_SLICE}/app-gnome-com.microsoft.VSCode-100.scope"
VSCODE_OWN_SCOPE = f"{APP_SLICE}/app-com.microsoft.VSCode-100.scope"
FIREFOX_SCOPE = f"{APP_SLICE}/app-gnome-org.mozilla.firefox-400.scope"
CHROME_SCOPE = f"{APP_SLICE}/app-gnome-google\\x2dchrome-500.scope"
DISCORD_SCOPE = f"{APP_SLICE}/app-flatpak-com.discordapp.Discord-57483081.scope"
DOCKER_SCOPE = "/system.slice/docker-37ce1c195240ddea9484e05eec64c597321ba90a6e72122fd85f93505ae079a8.scope"
GRADLE_COMMAND = ["/jdk/bin/java", "-Xmx4g", "org.gradle.launcher.daemon.bootstrap.GradleDaemon", "8.13"]


class FakeMachine:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="memguard-test-")
        self.proc = f"{self.root}/proc"
        self.sys = f"{self.root}/sys"
        self.sessions = f"{self.root}/sessions"
        self.state = f"{self.root}/state"
        for directory in (self.proc, self.sys, self.sessions, self.state):
            os.makedirs(directory)
        self.write("proc/uptime", f"{UPTIME_SECONDS}.00 1.00\n")
        self.add(1, 0, "systemd", ["/usr/lib/systemd/systemd"], uid=0, cgroup="/init.scope")
        self.add(SYSTEMD_USER_PID, 1, "systemd", ["/usr/lib/systemd/systemd", "--user"],
                 cgroup=f"{USER_MANAGER}/init.scope")

    def remove(self):
        shutil.rmtree(self.root)

    def write(self, relative_path, content):
        path = f"{self.root}/{relative_path}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as target:
            target.write(content)

    def add(self, pid, ppid, comm, command=None, *, mb=0, swap_mb=0, uid=OWN_UID, cgroup=APP_SLICE, tty=0,
            age=UPTIME_SECONDS // 2, cpu_ticks=0, oom_score_adj=200):
        start_ticks = (UPTIME_SECONDS - age) * CLOCK_TICKS_PER_SECOND
        stat = f"{pid} ({comm}) S {ppid} {pid} {pid} {tty} -1 0 0 0 0 0 {cpu_ticks} 0 0 0 20 0 1 0 {start_ticks} 0\n"
        self.write(f"proc/{pid}/stat", stat)
        self.write(f"proc/{pid}/status", f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
                                         f"VmRSS:\t99999999 kB\nRssAnon:\t{mb * 1024} kB\nVmSwap:\t{swap_mb * 1024} kB\n")
        self.write(f"proc/{pid}/cmdline", "\0".join(command or [comm]) + "\0")
        self.write(f"proc/{pid}/cgroup", f"0::{cgroup}\n")
        self.write(f"proc/{pid}/oom_score_adj", f"{oom_score_adj}\n")

    def set_memory(self, available_pct, swap_total_kb=8_388_604, swap_free_kb=8_000_000, psi=(0.0, 0.0), zram_bytes=None, full_stall_usec=0,
                   oom_kills=0):
        self.write("proc/meminfo", f"MemTotal: {TOTAL_KB} kB\nMemAvailable: {int(TOTAL_KB * available_pct / 100)} kB\n"
                                   f"SwapTotal: {swap_total_kb} kB\nSwapFree: {swap_free_kb} kB\n")
        if psi:
            self.write("proc/pressure/memory", "".join(
                f"{kind} avg10={value:.2f} avg60=0.00 avg300=0.00 total={full_stall_usec}\n" for kind, value in zip(("some", "full"), psi)
            ))
        self.write("proc/vmstat", f"nr_free_pages 1\noom_kill {oom_kills}\nnuma_hit 1\n")
        swaps = "Filename Type Size Used Priority\n"
        if zram_bytes is not None:
            swaps += "/dev/zram0 partition 8388604 1 100\n"
            self.write("sys/block/zram0/mm_stat", f"4096 100 {zram_bytes} 0 {zram_bytes} 0 0 0 0\n")
        self.write("proc/swaps", swaps)

    def scan(self):
        return ProcessScanner(self.proc).scan()

    def config(self, **overrides):
        config = load_config(self.state)
        vars(config).update(overrides)
        return config

    def add_editor_and_terminal_work(self):
        code = "/usr/share/code/code"
        self.add(100, SYSTEMD_USER_PID, "code", [code], mb=90, cgroup=VSCODE_OWN_SCOPE)
        self.add(101, 100, "code", [f"{code} --type=zygote"], mb=10, cgroup=VSCODE_LAUNCHER_SCOPE)
        self.add(102, 101, "code", [f"{code} --type=renderer --lang=en-US"], mb=300, cgroup=VSCODE_LAUNCHER_SCOPE)
        self.add(103, 100, "code", [f"{code} --type=utility --utility-sub-type=node.mojom.NodeService"], mb=40,
                 cgroup=VSCODE_OWN_SCOPE)
        self.add(110, 103, "zsh", ["/bin/zsh"], mb=5, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.add(111, 110, "node", ["node", "server.js"], mb=900, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.add(120, 103, "claude", ["claude", "--resume", "x"], mb=300, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.add(121, 120, "uv", ["uv", "run", "mcp"], mb=20, cgroup=VSCODE_OWN_SCOPE)
        self.add(122, 121, "python3", ["python3", "mcp.py"], mb=180, cgroup=VSCODE_OWN_SCOPE)
        self.add(130, 120, "zsh", ["/bin/zsh", "-c", "npm run dev"], mb=3, cgroup=VSCODE_OWN_SCOPE)
        self.add(131, 130, "node", ["node", "dev.js"], mb=50, age=90_000, cgroup=VSCODE_OWN_SCOPE)
        self.write("sessions/120.json", '{"pid": 120, "name": "fix login", "status": "idle", '
                                        '"statusUpdatedAt": 1999740800000}')

    def add_gradle(self):
        self.add(140, SYSTEMD_USER_PID, "java", GRADLE_COMMAND, mb=2800, cgroup=VSCODE_OWN_SCOPE)
        self.add(141, 140, "java", ["/jdk/bin/java", "org.jetbrains.kotlin.daemon.KotlinCompileDaemon"], mb=600,
                 cgroup=VSCODE_OWN_SCOPE)
        self.add(142, 140, "aapt2", ["aapt2", "daemon"], mb=100, cgroup=VSCODE_OWN_SCOPE)

    def add_browsers_and_apps(self):
        firefox = "/usr/lib64/firefox/firefox"
        self.add(400, SYSTEMD_USER_PID, "firefox", [firefox], mb=330, cgroup=FIREFOX_SCOPE)
        self.add(401, 400, "forkserver", [firefox, "-contentproc"], mb=5, cgroup=FIREFOX_SCOPE)
        firefox_children = [
            (410, "Isolated Web Co", 250, 200), (411, "Isolated Web Co", 800, 133), (412, "Web Content", 20, 233),
            (413, "WebExtensions", 260, 200), (414, "Privileged Cont", 150, 200), (415, "Isolated Servic", 120, 200),
        ]
        for pid, comm, mb, oom_score_adj in firefox_children:
            self.add(pid, 401, comm, [f"{firefox} -contentproc -isForBrowser"], mb=mb, cgroup=FIREFOX_SCOPE,
                     oom_score_adj=oom_score_adj)
        chrome = "/opt/google/chrome/chrome"
        self.add(500, SYSTEMD_USER_PID, "chrome", [chrome], mb=200, cgroup=CHROME_SCOPE)
        self.add(501, 500, "chrome", [f"{chrome} --type=renderer --lang=en"], mb=200, swap_mb=100, cgroup=CHROME_SCOPE)
        self.add(502, 500, "chrome", [f"{chrome} --type=renderer --extension-process"], mb=300, cgroup=CHROME_SCOPE)
        self.add(503, 500, "chrome", [f"{chrome} --type=utility"], mb=300, cgroup=CHROME_SCOPE)
        self.add(600, SYSTEMD_USER_PID, "com.discordapp.", ["/bin/bash", "/app/bin/com.discordapp.Discord"], mb=1,
                 cgroup=DISCORD_SCOPE)
        self.add(601, 600, "Discord", ["/app/discord/Discord --type=renderer"], mb=400, cgroup=DISCORD_SCOPE)

    def add_leaking_dev_server(self):
        """July 22: a next-server grew to 7.3 GB under npm in an editor terminal."""
        self.add(800, 110, "npm run dev", ["npm run dev"], mb=60, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.add(801, 800, "sh", ["sh", "-c", "next dev"], mb=1, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.add(802, 801, "next-server (v1", ["next-server (v16.2.6)"], mb=7475, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)

    def remove_process(self, pid):
        shutil.rmtree(f"{self.proc}/{pid}")

    def add_containers(self):
        self.add(700, 1, "dockerd", ["/usr/bin/dockerd"], mb=60, uid=0, cgroup="/system.slice/docker.service")
        self.add(701, 1, "containerd-shim", ["containerd-shim-runc-v2"], mb=10, uid=0,
                 cgroup="/system.slice/containerd.service")
        self.add(702, 701, "postgres", ["postgres: checkpointer "], mb=1500, uid=999, cgroup=DOCKER_SCOPE)
        self.add(703, 701, "chrome", ["/usr/bin/chrome --type=renderer"], mb=500, cgroup=DOCKER_SCOPE)
        self.add(710, SYSTEMD_USER_PID, "node", ["node", "cli.js"], mb=57,
                 cgroup="/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-42ff.scope/container")
