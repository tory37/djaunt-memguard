"""The daemon: samples memory, settles the tier, alerts, and publishes state. Never ends a process."""
import fcntl
import os
import select
import signal
import sys
import time

from . import memlock
from .config import load_config
from .culprits import biggest_owner_message
from .notify import BackgroundCommands, Notifier
from .probe import SwapGrowth, read_sample
from .reclaim import safe_only
from .state import StateDir, build_state, target_for
from .survey import Surveyor
from .tier import CRITICAL, OK, TIER_NAMES, TierTracker, evaluate_raw_tier

CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "djt-memguard")
PRESSURE_FILE = "/proc/pressure/memory"
# The kernel accepts an unprivileged trigger only with a window that is a multiple of 2 s.
PSI_WINDOW_USEC = 2_000_000
ESCALATION_SURVEY_MAX_AGE_SECONDS = 2
FAILED_ALERT_RETRY_SECONDS = 30
NEVER = float("-inf")


def open_psi_trigger(stall_ms, path=PRESSURE_FILE):
    """A file descriptor that polls POLLPRI on memory stalls, or None when PSI is unavailable."""
    try:
        psi_fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        os.write(psi_fd, f"some {stall_ms * 1000} {PSI_WINDOW_USEC}\0".encode())
    except OSError:
        os.close(psi_fd)
        return None
    return psi_fd


class Daemon:
    def __init__(self, state_dir, config, surveyor=None, sample_memory=read_sample, clock=time.monotonic):
        self.state_dir = state_dir
        self.config = config
        self.surveyor = surveyor or Surveyor(config)
        self.sample_memory = sample_memory
        self.clock = clock
        self.tracker = TierTracker(config)
        self.swap_growth = SwapGrowth(config.SWAP_GROWTH_WINDOW_SECONDS)
        self.commands = BackgroundCommands()
        self.notifier = Notifier(self.commands, state_dir.log, self.start_reclaim)
        self.psi_fd = None
        self.raw_tier = OK
        self.survey = None
        self.surveyed_at = self.published_at = self.alerted_at = self.relieved_at = NEVER
        self.sampled_at = NEVER

    def start(self):
        published = self.state_dir.read_published()
        if published:
            self.tracker.settled = published["tier"]
        self.psi_fd = open_psi_trigger(self.config.PSI_TRIGGER_STALL_MS)
        wake = "PSI trigger" if self.psi_fd is not None else "polling only, no PSI trigger"
        self.state_dir.log(
            f"daemon started (pid {os.getpid()}, poll {self.config.POLL_SECONDS}s, {wake}, {memlock.lock_memory()})"
        )

    def tick(self):
        now = self.sampled_at = self.clock()
        sample = self.sample_memory()
        sample.swap_growth_gb_per_min = self.swap_growth.update(now, sample.swap_used_gb)
        self.raw_tier, reason = evaluate_raw_tier(sample, self.config)
        tier_changed = self.tracker.update(self.raw_tier, now)
        tier = self.tracker.settled

        self.refresh_survey(now, tier_changed)
        paused = self.state_dir.paused_until() is not None
        if not paused:
            self.alert_if_due(sample, tier, reason, tier_changed, now)
            self.relieve_if_due(tier, now)
        if tier_changed or now - self.published_at >= self.config.PUBLISH_SECONDS:
            self.publish(build_state(sample, tier, reason, self.survey, paused, self.config), now)

    def refresh_survey(self, now, tier_changed):
        if tier_changed:
            max_age = ESCALATION_SURVEY_MAX_AGE_SECONDS
        elif max(self.raw_tier, self.tracker.settled) > OK:
            max_age = self.config.ELEVATED_OWNER_REFRESH_SECONDS
        else:
            max_age = self.config.OWNER_REFRESH_SECONDS
        if now - self.surveyed_at >= max_age:
            self.survey = self.surveyor.survey()
            self.surveyed_at = now

    def alert_if_due(self, sample, tier, reason, tier_changed, now):
        if self.notifier.delivery_failed and now - self.alerted_at >= FAILED_ALERT_RETRY_SECONDS:
            self.alerted_at = NEVER
        if tier_changed:
            # Alert before any disk write: under pressure the write may stall.
            self.alert(sample, tier, reason, now)
            self.state_dir.log(f"tier -> {TIER_NAMES[tier]} ({reason})")
            if tier > OK:
                self.record_incident(tier, reason, sample)
        elif tier > OK and now - self.alerted_at >= self.config.REALERT_SECONDS:
            self.alert(sample, tier, reason, now)
            self.state_dir.log(f"still {TIER_NAMES[tier]} ({reason}), alerting again")

    def alert(self, sample, tier, reason, now):
        self.alerted_at = now
        if tier == OK:
            self.notifier.send("Memory recovered", f"Back to healthy: {reason}.", "low")
            return
        message = f"{reason[0].upper()}{reason[1:]}. {biggest_owner_message(self.survey.owners)}"
        if tier < CRITICAL:
            self.notifier.send("Memory getting tight", message)
            return
        target_gb = target_for(sample, self.survey, self.config)
        has_idle_tabs = bool(safe_only(self.survey.candidates))
        label = f"Free about {target_gb:.1f} GB of idle tabs" if has_idle_tabs else None
        self.notifier.send("Memory critical: act now", message, "critical", label)

    def start_reclaim(self):
        self.state_dir.log("reclaim requested from the alert")
        self.run_cli(
            ["reclaim", "--safe"],
            lambda _exit_code, last_line: self.notifier.send("Idle tabs", last_line or "Reclaim failed", "low"),
        )

    def relieve_if_due(self, tier, now):
        cooled_down = now - self.relieved_at >= self.config.RELIEF_COOLDOWN_SECONDS
        if self.config.ENABLE_RELIEF and tier > OK and cooled_down:
            self.relieved_at = now
            self.run_cli(["relief"])

    def run_cli(self, arguments, on_exit=None):
        try:
            self.commands.start([sys.executable, CLI, *arguments], on_exit=on_exit)
        except OSError as error:
            self.state_dir.log(f"could not run {' '.join(arguments)}: {error}")

    def record_incident(self, tier, reason, sample):
        try:
            self.state_dir.record_incident(TIER_NAMES[tier], reason, sample, self.survey, os.getuid())
        except OSError as error:
            self.state_dir.log(f"incident not recorded: {error}")

    def publish(self, state, now):
        try:
            self.state_dir.publish(state)
            self.published_at = now
        except OSError as error:
            self.state_dir.log(f"state not published: {error}")

    def wait(self):
        """Sleeps until the next sample is due or the kernel reports a stall, serving alert clicks meanwhile."""
        is_rising = self.raw_tier > self.tracker.settled
        interval = self.config.ELEVATED_POLL_SECONDS if is_rising else self.config.POLL_SECONDS
        deadline = self.sampled_at + interval
        # A stall wakes us once per window; never sample faster than the elevated rate.
        earliest = self.sampled_at + self.config.ELEVATED_POLL_SECONDS
        stalled = False
        while True:
            now = self.clock()
            until = earliest if stalled else deadline
            if now >= until:
                return
            if self.poll_events(until - now, watch_stalls=not stalled):
                stalled = True

    def poll_events(self, timeout_seconds, watch_stalls):
        """Returns True when the kernel reported a memory stall."""
        poller = select.poll()
        if watch_stalls and self.psi_fd is not None:
            poller.register(self.psi_fd, select.POLLPRI)
        outputs = self.commands.open_fds()
        for fd in outputs:
            poller.register(fd, select.POLLIN)

        stalled = False
        for fd, event in poller.poll(max(1, int(timeout_seconds * 1000))):
            if fd in outputs:
                outputs[fd].read_available()
            elif event & select.POLLERR:
                self.state_dir.log("PSI trigger lost, polling only")
                os.close(self.psi_fd)
                self.psi_fd = None
            else:
                stalled = True
        self.commands.collect_finished()
        return stalled

    def run_forever(self):
        self.start()
        while True:
            self.tick()
            self.wait()


def main():
    state_dir = StateDir()
    lock = open(state_dir.lock_file, "w", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("djt-memguardd is already running for this state directory")

    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(stop_signal, lambda *_: sys.exit(0))
    try:
        Daemon(state_dir, load_config(state_dir.path)).run_forever()
    finally:
        state_dir.log("daemon stopping")
