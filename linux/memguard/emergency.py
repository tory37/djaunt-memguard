"""The last-resort stop: at the brink of a lock-up, ends one target and reports it."""
from types import SimpleNamespace

from .stopping import StopRun

NEVER = float("-inf")
EXIT_CHECK_SECONDS = 0.25
# Freed pages take a moment to show up in MemAvailable.
MEMORY_RETURN_SECONDS = 0.5
KILL_WAIT_SECONDS = 1.5
NOTHING_TO_STOP_RETRY_SECONDS = 30


def brink_reason(sample, stall_pct, config):
    """Why the machine is about to lock up, or None. Both rules need low system-wide
    memory, so a container stalling at its own limit never matches."""
    available = f"only {sample.available_pct:.1f}% of RAM was available ({sample.available_gb:.1f} GB)"
    is_stalled = stall_pct is not None and stall_pct >= config.EMERGENCY_STALL_PCT
    if sample.available_pct <= config.EMERGENCY_AVAILABLE_PCT and is_stalled:
        return f"{available} and everything was stalled on memory {stall_pct:.0f}% of the time"
    is_swap_exhausted = sample.swap_free_pct is None or sample.swap_free_pct <= config.EMERGENCY_SWAP_FREE_PCT
    if sample.available_pct <= config.EMERGENCY_FLOOR_AVAILABLE_PCT and is_swap_exhausted:
        swap = "there is no swap" if sample.swap_free_pct is None else "swap was full"
        return f"{available} and {swap}"
    return None


class EmergencyStop:
    """Moves one step per sample, so the daemon keeps sampling while a target exits."""

    def __init__(self, config, scanner, log, on_finished, signaller=None):
        self.config = config
        self.scanner = scanner
        self.log = log
        self.on_finished = on_finished
        self.signaller = signaller
        self.brink_count = 0
        self.not_before = NEVER
        self.active = None

    def observe(self, sample, stall_pct, now, look):
        """look() returns a fresh view of all processes, with .emergency_target and .working_directory."""
        if self.active:
            self._advance(sample, now)
            return
        if not self.config.ENABLE_EMERGENCY_STOP or now < self.not_before:
            self.brink_count = 0
            return
        reason = brink_reason(sample, stall_pct, self.config)
        if reason is None:
            self.brink_count = 0
            return
        self.brink_count += 1
        if self.brink_count >= self.config.EMERGENCY_AFTER:
            self.brink_count = 0
            self._begin(sample, reason, now, look())

    def _begin(self, sample, reason, now, view):
        target = view.emergency_target
        if target is None:
            self.not_before = now + NOTHING_TO_STOP_RETRY_SECONDS
            self.log(f"last-resort stop: {reason}, but nothing may be stopped")
            return
        main_pid = target.root_pid or max(target.processes, key=lambda process: process.footprint_kb).pid
        directory = self.scanner.working_directory(main_pid)
        run = StopRun(target, self.scanner, self.signaller)
        if not run.request_exit():
            run.close()
            self.not_before = now + self.config.EMERGENCY_SETTLE_SECONDS
            self.log(f"last-resort stop: {target.label} was already gone")
            return
        self.active = SimpleNamespace(
            target=target, run=run, reason=reason, view=view, directory=directory, sample_before=sample,
            began_at=now, kill_at=None, exited_at=None,
        )
        pids = " ".join(str(process.pid) for process in target.processes)
        self.log(f"last-resort stop: ending {target.label} (pid {pids}) because {reason}")

    def _advance(self, sample, now):
        active = self.active
        if active.exited_at is None and not active.run.survivors():
            active.exited_at = now
        if active.exited_at is not None:
            if now - active.exited_at >= MEMORY_RETURN_SECONDS:
                self._finish(sample, now, has_exited=True)
        elif active.kill_at is None:
            if now - active.began_at >= self.config.EMERGENCY_GRACE_SECONDS:
                active.run.kill_survivors()
                active.kill_at = now
        elif now - active.kill_at >= KILL_WAIT_SECONDS:
            self._finish(sample, now, has_exited=False)

    def _finish(self, sample, now, has_exited):
        finished, self.active = self.active, None
        finished.run.close()
        finished.sample_after = sample
        finished.has_exited = has_exited
        self.not_before = now + self.config.EMERGENCY_SETTLE_SECONDS
        self.on_finished(finished)
