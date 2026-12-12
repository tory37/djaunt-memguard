"""Ends idle renderers, only on an explicit user command, re-checked at the moment of the signal."""
import os
import signal

from .candidates import SAFE, skip_reason
from .probe import KB_PER_GB
from .processes import cpu_percent


class Refused(Exception):
    pass


def total_gb(candidates):
    return sum(candidate.kb for candidate in candidates) / KB_PER_GB


def safe_only(candidates):
    return [candidate for candidate in candidates if candidate.risk == SAFE]


def reclaim_target_gb(available_pct, mem_total_gb, safe_available_gb, config):
    """GB that lifts available memory RECLAIM_MARGIN_PCT over WARN, bounded by the floor and by what tabs hold."""
    goal_pct = config.WARN_AVAILABLE_PCT + config.RECLAIM_MARGIN_PCT
    needed_gb = (goal_pct - available_pct) / 100 * mem_total_gb
    return min(max(needed_gb, config.RECLAIM_FLOOR_GB), safe_available_gb)


def choose_until(candidates, target_gb):
    """SAFE candidates, largest first, until their total reaches the target."""
    chosen = []
    for candidate in safe_only(candidates):
        if total_gb(chosen) >= target_gb:
            break
        chosen.append(candidate)
    return chosen


def terminate(candidate, listing_table, scanner, config, own_uid=None, send_signal=signal.pidfd_send_signal):
    """Signals one candidate, or raises Refused. The pidfd is opened before the
    re-check, so the process that passes it is the one that gets the signal."""
    own_uid = os.getuid() if own_uid is None else own_uid
    try:
        pidfd = os.pidfd_open(candidate.pid)
    except OSError as error:
        raise Refused(f"pid {candidate.pid} no longer exists") from error
    try:
        table = scanner.scan()
        process = table.get(candidate.pid)
        if process is None or process.start_ticks != candidate.start_ticks:
            raise Refused(f"pid {candidate.pid} now belongs to a different process")
        cpu = cpu_percent(listing_table, table, candidate.pid)
        reason = skip_reason(process, table, cpu, own_uid, config)
        if reason:
            raise Refused(f"pid {candidate.pid} is no longer a candidate: {reason}")
        send_signal(pidfd, signal.SIGTERM)
    except ProcessLookupError as error:
        raise Refused(f"pid {candidate.pid} exited on its own") from error
    finally:
        os.close(pidfd)
