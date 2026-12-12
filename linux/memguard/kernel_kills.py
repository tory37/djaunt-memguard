"""Explains the kernel's own OOM kills, read from its log."""
import re
from types import SimpleNamespace

from . import identity

OOM_CONTEXT = re.compile(r"oom-kill:constraint=(\w+),.*?(?:oom_memcg=(?P<limit>[^,]*),.*)?task=.*,pid=(?P<pid>\d+),uid=")
KILLED = re.compile(r"(?P<scope>Memory cgroup out of memory|Out of memory)[^:]*: Killed process (?P<pid>\d+) "
                    r"\((?P<name>.*)\) total-vm:\d+kB, anon-rss:(?P<anon_kb>\d+)kB")


def kernel_log_command(since_epoch):
    return [
        "journalctl", "--dmesg", "--no-pager", "--output=cat", f"--since=@{int(since_epoch)}",
        "--grep=oom-kill:|Killed process",
    ]


def describe_limit(cgroup):
    engine = identity.container_engine(SimpleNamespace(comm="", cgroup=cgroup))
    if engine:
        return f"a {engine.capitalize()} container"
    unit = cgroup.rstrip("/").rpartition("/")[2]
    return identity.decode_systemd_escapes(unit) if unit else "a group of processes"


def parse_kernel_log(lines):
    """One record per kill. limited_to is None when the whole machine ran out."""
    limits = {}
    kills = []
    for line in lines:
        context = OOM_CONTEXT.search(line)
        if context:
            limits[context["pid"]] = context["limit"] or ""
            continue
        killed = KILLED.search(line)
        if killed:
            is_limited = killed["scope"].startswith("Memory cgroup")
            kills.append(SimpleNamespace(
                pid=int(killed["pid"]), name=killed["name"].split(" (")[0], kb=int(killed["anon_kb"]),
                limited_to=describe_limit(limits.get(killed["pid"], "")) if is_limited else None,
            ))
    return kills
