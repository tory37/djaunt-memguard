"""Process table read straight from /proc, ranked by private memory."""
import os
import time

KTHREADD_PID = 2
MAX_ANCESTOR_HOPS = 64
CLOCK_TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK")
# A younger process may still be about to change its title or cgroup.
IDENTITY_CACHE_MIN_AGE_SECONDS = 10


class Process:
    __slots__ = (
        "pid", "ppid", "uid", "comm", "command", "cgroup", "tty",
        "start_ticks", "cpu_ticks", "age_seconds", "footprint_kb", "oom_score_adj",
    )

    @property
    def executable(self):
        # Chromium and Firefox children rewrite argv into one space-joined string.
        return os.path.basename(self.command.split(" -", 1)[0].split("\0", 1)[0]).strip()

    @property
    def arguments(self):
        return self.command.replace("\0", " ").split()


class ProcessTable:
    def __init__(self, processes, taken_at):
        self.by_pid = {process.pid: process for process in processes}
        self.taken_at = taken_at

    def __iter__(self):
        return iter(self.by_pid.values())

    def get(self, pid):
        return self.by_pid.get(pid)

    def ancestors(self, process):
        """Yields parent, grandparent, ... up to but not including PID 1."""
        hops = 0
        ancestor = self.by_pid.get(process.ppid)
        while ancestor and ancestor.pid > 1 and hops < MAX_ANCESTOR_HOPS:
            yield ancestor
            ancestor = self.by_pid.get(ancestor.ppid)
            hops += 1


class ProcessScanner:
    """Scans /proc. Reuses titles and cgroups between scans, because reading
    another process's title touches its memory and can stall under pressure."""

    def __init__(self, proc_root="/proc"):
        self.proc_root = proc_root
        self.identities = {}

    def scan(self):
        uptime = float(self._read("uptime").split()[0])
        processes = []
        identities = {}
        for entry in os.listdir(self.proc_root):
            if not entry.isdigit():
                continue
            try:
                process = self._read_process(entry, uptime, identities)
            except (OSError, ValueError, IndexError):
                continue
            if process:
                processes.append(process)
        self.identities = identities
        return ProcessTable(processes, time.monotonic())

    def start_ticks(self, pid):
        """Start time of whatever has this PID now, or None."""
        try:
            stat = self._read(f"{pid}/stat")
        except OSError:
            return None
        return int(stat[stat.rindex(")") + 2:].split()[19])

    def working_directory(self, pid):
        try:
            return os.readlink(f"{self.proc_root}/{pid}/cwd")
        except OSError:
            return None

    def _read(self, relative_path):
        with open(f"{self.proc_root}/{relative_path}", "rb") as source:
            return source.read().decode("utf-8", "replace")

    def _read_process(self, pid, uptime, identities):
        stat = self._read(f"{pid}/stat")
        comm_end = stat.rindex(")")
        fields = stat[comm_end + 2:].split()
        process = Process()
        process.pid = int(pid)
        process.ppid = int(fields[1])
        if KTHREADD_PID in (process.pid, process.ppid):
            return None
        process.comm = stat[stat.index("(") + 1:comm_end]
        process.tty = int(fields[4])
        process.cpu_ticks = int(fields[11]) + int(fields[12])
        process.start_ticks = int(fields[19])
        process.age_seconds = max(0, int(uptime - process.start_ticks / CLOCK_TICKS_PER_SECOND))
        process.uid, process.footprint_kb = self._read_status(pid)

        identity_key = (process.pid, process.start_ticks, process.comm)
        identity = self.identities.get(identity_key)
        if identity is None:
            identity = (self._read(f"{pid}/cmdline").rstrip("\0"), self._read_cgroup(pid))
        if process.age_seconds >= IDENTITY_CACHE_MIN_AGE_SECONDS:
            identities[identity_key] = identity
        process.command, process.cgroup = identity

        process.oom_score_adj = None
        if "-contentproc" in process.command:
            process.oom_score_adj = int(self._read(f"{pid}/oom_score_adj"))
        return process

    def _read_status(self, pid):
        uid = footprint_kb = 0
        for line in self._read(f"{pid}/status").splitlines():
            if line.startswith("Uid:"):
                uid = int(line.split()[1])
            elif line.startswith(("RssAnon:", "VmSwap:")):
                footprint_kb += int(line.split()[1])
        return uid, footprint_kb

    def _read_cgroup(self, pid):
        for line in self._read(f"{pid}/cgroup").splitlines():
            if line.startswith("0::"):
                return line[3:]
        return ""


def cpu_percent(earlier_table, later_table, pid):
    """Percent of one core between two scans, or None if not the same process in both."""
    earlier, later = earlier_table.get(pid), later_table.get(pid)
    elapsed = later_table.taken_at - earlier_table.taken_at
    if not earlier or not later or earlier.start_ticks != later.start_ticks or elapsed <= 0:
        return None
    return (later.cpu_ticks - earlier.cpu_ticks) * 100 / CLOCK_TICKS_PER_SECOND / elapsed
