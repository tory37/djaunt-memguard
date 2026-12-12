"""Compresses idle background apps into swap through memory.reclaim. Ends no process."""
import errno
import os
import time

from .identity import app_id_from_unit, app_kind_and_label
from .probe import BYTES_PER_GB, read_sample, read_text_or_none

IDLE_MEASURE_SECONDS = 1.0
RECLAIM_STEP_BYTES = 64 * 1024 * 1024


def user_app_slice(cgroup_root="/sys/fs/cgroup"):
    uid = os.getuid()
    return f"{cgroup_root}/user.slice/user-{uid}.slice/user@{uid}.service/app.slice"


def skip_reason(sample, config):
    if sample.swap_free_pct is None:
        return "no swap to compress into"
    if sample.swap_free_pct <= config.RELIEF_MIN_SWAP_FREE_PCT:
        return f"swap nearly full ({sample.swap_free_pct:.0f}% free)"
    return None


def cpu_usage_usec(app_path):
    stats = read_text_or_none(f"{app_path}/cpu.stat") or ""
    for line in stats.splitlines():
        if line.startswith("usage_usec "):
            return int(line.split()[1])
    return None


def anonymous_bytes(app_path):
    stats = read_text_or_none(f"{app_path}/memory.stat") or ""
    for line in stats.splitlines():
        if line.startswith("anon "):
            return int(line.split()[1])
    return 0


def idle_apps(app_slice, config, sleep=time.sleep):
    """Paths of desktop app cgroups that used almost no CPU while watched, largest first."""
    try:
        units = [unit for unit in os.listdir(app_slice) if unit.startswith("app-") and not unit.endswith(".slice")]
    except OSError:
        return []
    paths = [f"{app_slice}/{unit}" for unit in units if app_id_from_unit(unit)]
    usage_before = {path: cpu_usage_usec(path) for path in paths}
    started = time.monotonic()
    sleep(IDLE_MEASURE_SECONDS)
    elapsed_usec = max(time.monotonic() - started, IDLE_MEASURE_SECONDS) * 1_000_000

    idle = []
    for path in paths:
        before, after = usage_before[path], cpu_usage_usec(path)
        if before is None or after is None:
            continue
        if (after - before) * 100 / elapsed_usec <= config.CANDIDATE_IDLE_CPU_MAX:
            idle.append(path)
    return sorted(idle, key=anonymous_bytes, reverse=True)


def request_reclaim(app_path, byte_count):
    """Returns False when the kernel could not reclaim the full amount."""
    for request in (f"{byte_count} swappiness=max", str(byte_count)):
        reclaim_fd = os.open(f"{app_path}/memory.reclaim", os.O_WRONLY)
        try:
            os.write(reclaim_fd, request.encode())
            return True
        except OSError as error:
            if error.errno == errno.EAGAIN:
                return False
            # Kernels before 6.16 reject swappiness=max; retry with the plain form.
            if error.errno != errno.EINVAL:
                raise
        finally:
            os.close(reclaim_fd)
    return False


def compress_app(app_path, config, deadline, has_room):
    before = anonymous_bytes(app_path)
    remaining = int(before * config.RELIEF_APP_PCT / 100)
    while remaining > 0 and time.monotonic() < deadline and has_room():
        step = min(remaining, RECLAIM_STEP_BYTES)
        if not request_reclaim(app_path, step):
            break
        remaining -= step
    return max(0, before - anonymous_bytes(app_path))


def run_relief(config, log, app_slice=None, sample_memory=read_sample, sleep=time.sleep):
    """Returns a one-line result."""
    blocked = skip_reason(sample_memory(), config)
    if blocked:
        log(f"relief skipped: {blocked}")
        return f"relief skipped: {blocked}"

    def has_room():
        return skip_reason(sample_memory(), config) is None

    deadline = time.monotonic() + config.RELIEF_MAX_SECONDS
    compressed_by_app = {}
    for app_path in idle_apps(app_slice or user_app_slice(), config, sleep):
        if time.monotonic() >= deadline:
            break
        _, label = app_kind_and_label(app_id_from_unit(os.path.basename(app_path)))
        try:
            compressed = compress_app(app_path, config, deadline, has_room)
        except OSError as error:
            log(f"relief could not compress {label}: {error.strerror}")
            continue
        compressed_by_app[label] = compressed_by_app.get(label, 0) + compressed

    total_gb = sum(compressed_by_app.values()) / BYTES_PER_GB
    labels = ", ".join(label for label, compressed in compressed_by_app.items() if compressed) or "no idle apps"
    result = f"moved {total_gb:.2f} GB of idle app memory into swap ({labels}); nothing was ended"
    log(f"relief: {result}")
    return result
