"""Samples system memory state from /proc and /sys without forking."""
import os
import time
from collections import deque
from types import SimpleNamespace

KB_PER_GB = 1048576
BYTES_PER_GB = 1073741824
ZRAM_MEM_USED_TOTAL_FIELD = 2


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as source:
        return source.read()


def read_text_or_none(path):
    try:
        return read_text(path)
    except OSError:
        return None


def read_meminfo_kb(proc_root):
    meminfo = {}
    for line in read_text(f"{proc_root}/meminfo").splitlines():
        key, _, value = line.partition(":")
        meminfo[key] = int(value.split()[0])
    return meminfo


def read_pressure(proc_root):
    """Returns (some avg10, full avg10, full total in usec), all None on a kernel without PSI."""
    text = read_text_or_none(f"{proc_root}/pressure/memory")
    if not text:
        return None, None, None
    averages, totals = {}, {}
    for line in text.splitlines():
        kind, avg10, *_, total = line.split()
        averages[kind] = float(avg10.partition("=")[2])
        totals[kind] = int(total.partition("=")[2])
    return averages.get("some"), averages.get("full"), totals.get("full")


def read_oom_kill_count(proc_root):
    """Processes the kernel has OOM-killed since boot, containers included."""
    _, found, rest = (read_text_or_none(f"{proc_root}/vmstat") or "").partition("\noom_kill ")
    return int(rest.split(None, 1)[0]) if found else None


def read_zram_ram_gb(proc_root, sys_root):
    """Real RAM held by zram swap devices, or None without zram."""
    swaps = read_text_or_none(f"{proc_root}/swaps") or ""
    used_bytes = None
    for line in swaps.splitlines():
        device = line.split()[0] if line.split() else ""
        if not device.startswith("/dev/zram"):
            continue
        stats = read_text_or_none(f"{sys_root}/block/{os.path.basename(device)}/mm_stat")
        if stats:
            used_bytes = (used_bytes or 0) + int(stats.split()[ZRAM_MEM_USED_TOTAL_FIELD])
    return None if used_bytes is None else used_bytes / BYTES_PER_GB


def read_sample(proc_root="/proc", sys_root="/sys"):
    meminfo = read_meminfo_kb(proc_root)
    total_kb = meminfo["MemTotal"]
    swap_total_kb = meminfo.get("SwapTotal", 0)
    swap_free_kb = meminfo.get("SwapFree", 0)
    psi_some, psi_full, psi_full_total_usec = read_pressure(proc_root)
    return SimpleNamespace(
        epoch=int(time.time()),
        mem_total_gb=total_kb / KB_PER_GB,
        available_gb=meminfo["MemAvailable"] / KB_PER_GB,
        available_pct=meminfo["MemAvailable"] * 100 / total_kb,
        swap_total_gb=swap_total_kb / KB_PER_GB,
        swap_used_gb=(swap_total_kb - swap_free_kb) / KB_PER_GB,
        swap_free_gb=swap_free_kb / KB_PER_GB,
        swap_free_pct=swap_free_kb * 100 / swap_total_kb if swap_total_kb else None,
        swap_growth_gb_per_min=0.0,
        zram_ram_gb=read_zram_ram_gb(proc_root, sys_root),
        psi_some_avg10=psi_some,
        psi_full_avg10=psi_full,
        psi_full_total_usec=psi_full_total_usec,
        oom_kill_count=read_oom_kill_count(proc_root),
    )


class SwapGrowth:
    """Swap growth rate in GB/min over roughly the last window_seconds."""

    def __init__(self, window_seconds):
        self.window_seconds = window_seconds
        self.history = deque()

    def update(self, now, swap_used_gb):
        while len(self.history) > 1 and now - self.history[1][0] >= self.window_seconds:
            self.history.popleft()
        self.history.append((now, swap_used_gb))
        oldest_time, oldest_used_gb = self.history[0]
        elapsed = now - oldest_time
        if elapsed < self.window_seconds:
            return 0.0
        return max(0.0, (swap_used_gb - oldest_used_gb) * 60 / elapsed)


class StallMeter:
    """Percent of recent time everything was stalled on memory. Reacts in
    seconds, where the kernel's own avg10 lags."""

    def __init__(self, window_seconds):
        self.window_seconds = window_seconds
        self.history = deque()

    def update(self, now, full_total_usec):
        """Returns None without PSI or until there is a full window of history."""
        if full_total_usec is None:
            return None
        self.history.append((now, full_total_usec))
        while len(self.history) > 2 and now - self.history[1][0] >= self.window_seconds:
            self.history.popleft()
        oldest_time, oldest_total_usec = self.history[0]
        elapsed = now - oldest_time
        if elapsed < self.window_seconds:
            return None
        return min(100.0, (full_total_usec - oldest_total_usec) / 10_000 / elapsed)
