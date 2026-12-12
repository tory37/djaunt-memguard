"""The daemon: samples memory, settles the tier, alerts, and publishes state.

It ends something on its own in one case only: the last-resort stop, at the brink of a lock-up (emergency.py)."""
import fcntl
import os
import select
import signal
import sys
import time
from types import SimpleNamespace

from . import memlock
from .alerts import (
    FREE_TABS, SHOW_REPORT, STOP, emergency_alert, kernel_kill_alert, tier_alert, unexplained_kernel_kill_alert,
)
from .config import load_config
from .emergency import EXIT_CHECK_SECONDS, NEVER, EmergencyStop
from .kernel_kills import kernel_log_command, parse_kernel_log
from .notify import BackgroundCommands, Notifier
from .probe import StallMeter, SwapGrowth, read_sample
from .state import StateDir, build_state, target_for
from .survey import Surveyor
from .tier import CRITICAL, OK, TIER_NAMES, WARN, TierTracker, evaluate_raw_tier

CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "djt-memguard")
PRESSURE_FILE = "/proc/pressure/memory"
# The kernel accepts an unprivileged trigger only with a window that is a multiple of 2 s.
PSI_WINDOW_USEC = 2_000_000
ESCALATION_SURVEY_MAX_AGE_SECONDS = 2
FAILED_ALERT_RETRY_SECONDS = 30
KERNEL_LOG_ATTEMPTS = 3
KERNEL_LOG_RETRY_SECONDS = 2
KERNEL_LOG_SLACK_SECONDS = 2
CLICK_RESULT_TITLES = {STOP: "Stop", FREE_TABS: "Idle tabs"}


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
    def __init__(self, state_dir, config, surveyor=None, sample_memory=read_sample, clock=time.monotonic,
                 signaller=None):
        self.state_dir = state_dir
        self.config = config
        self.surveyor = surveyor or Surveyor(config)
        self.sample_memory = sample_memory
        self.clock = clock
        self.tracker = TierTracker(config)
        self.swap_growth = SwapGrowth(config.SWAP_GROWTH_WINDOW_SECONDS)
        self.stall_meter = StallMeter(config.EMERGENCY_STALL_WINDOW_SECONDS)
        self.emergency = EmergencyStop(
            config, self.surveyor.scanner, state_dir.log, self.report_emergency, signaller,
        )
        self.commands = BackgroundCommands()
        self.notifier = Notifier(self.commands, state_dir.log, self.handle_click, clock)
        self.psi_fd = None
        self.raw_tier = OK
        self.tier_change_unannounced = False
        self.survey = None
        self.alert = None
        self.surveyed_at = self.published_at = self.relieved_at = self.sampled_at = NEVER
        self.alerted_at = self.interrupted_at = NEVER
        self.interrupted_at_pct = 100.0
        self.last_emergency = state_dir.read_emergency()
        self.oom_kills_seen, self.oom_checked_epoch = state_dir.oom_kills_seen_this_boot()
        self.reported_kills = set()
        self.kernel_log_retries = []
        self.limit_alerted_at = {}

    def start(self):
        published = self.state_dir.read_published()
        if published:
            self.tracker.settled = published["tier"]
        if self.last_emergency and not self.last_emergency["delivered"]:
            self.announce_emergency()
        self.psi_fd = open_psi_trigger(self.config.PSI_TRIGGER_STALL_MS)
        wake = "PSI trigger" if self.psi_fd is not None else "polling only, no PSI trigger"
        last_resort = "on" if self.config.ENABLE_EMERGENCY_STOP else "off"
        self.state_dir.log(
            f"daemon started (pid {os.getpid()}, poll {self.config.POLL_SECONDS}s, {wake}, "
            f"last-resort stop {last_resort}, {memlock.lock_memory()})"
        )

    def tick(self):
        now = self.sampled_at = self.clock()
        sample = self.sample_memory()
        sample.swap_growth_gb_per_min = self.swap_growth.update(now, sample.swap_used_gb)
        stall_pct = self.stall_meter.update(now, sample.psi_full_total_usec)
        self.raw_tier, reason = evaluate_raw_tier(sample, self.config)
        self.tier_change_unannounced |= self.tracker.update(self.raw_tier, now)
        tier = self.tracker.settled

        # First, before anything that forks or writes: at the brink those may never return.
        self.emergency.observe(sample, stall_pct, now, lambda: self.surveyor.look_for_emergency(sample))
        if self.emergency.active:
            return

        tier_changed, self.tier_change_unannounced = self.tier_change_unannounced, False
        self.refresh_survey(now, tier_changed)
        paused = self.state_dir.paused_until() is not None
        self.check_kernel_kills(sample, now, paused)
        self.notifier.retry_undelivered()
        if not paused:
            self.alert_if_due(sample, tier, reason, tier_changed, now)
            self.relieve_if_due(tier, now)
        if tier_changed or now - self.published_at >= self.config.PUBLISH_SECONDS:
            state = build_state(sample, tier, reason, self.survey, paused, self.config, self.last_emergency)
            self.publish(state, now)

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
            self.alerted_at = self.interrupted_at = NEVER
        if tier_changed:
            # Alert before any disk write: under pressure the write may stall.
            self.send_alert(sample, tier, reason, now)
            self.state_dir.log(f"tier -> {TIER_NAMES[tier]} ({reason})")
            if tier > OK:
                self.record_incident(TIER_NAMES[tier], reason, sample, self.survey)
        elif self.is_repeat_due(sample, tier, now):
            self.send_alert(sample, tier, reason, now)
            self.state_dir.log(f"still {TIER_NAMES[tier]} ({reason}), alerting again")

    def is_repeat_due(self, sample, tier, now):
        if tier == CRITICAL:
            return now - self.alerted_at >= self.config.REALERT_SECONDS
        return tier == WARN and self.warn_may_interrupt(sample, now)

    def warn_may_interrupt(self, sample, now):
        is_worse = sample.available_pct <= self.interrupted_at_pct - self.config.WARN_WORSE_PCT
        return is_worse or now - self.interrupted_at >= self.config.WARN_REALERT_SECONDS

    def send_alert(self, sample, tier, reason, now):
        self.alerted_at = now
        self.alert = tier_alert(tier, reason, self.survey, target_for(sample, self.survey, self.config))
        if tier == WARN and not self.warn_may_interrupt(sample, now):
            self.alert.urgency = "low"
        if self.alert.urgency != "low":
            self.interrupted_at = now
            self.interrupted_at_pct = sample.available_pct
        self.notifier.send(self.alert)

    def handle_click(self, name):
        arguments = next(arguments for button, _, arguments in self.alert.buttons if button == name)
        self.state_dir.log(f"clicked in the alert: {name}")
        if name == SHOW_REPORT:
            self.run_cli(arguments)
            # A click closes the alert, so put its other choices back, without a banner.
            self.notifier.send(SimpleNamespace(**{**vars(self.alert), "urgency": "low"}))
            return
        self.run_cli(arguments, lambda _exit_code, last_line: self.notifier.send(SimpleNamespace(
            title=CLICK_RESULT_TITLES[name], body=last_line or "It failed. See: djt-memguard log",
            urgency="normal", buttons=[],
        )))

    def report_emergency(self, finished):
        """Tells the user first, then writes it down."""
        alert = emergency_alert(finished)
        self.last_emergency = {
            "epoch": int(time.time()), "title": alert.title, "body": alert.body, "summary": alert.summary,
            "delivered": False,
        }
        self.announce_emergency()
        self.state_dir.log(f"{alert.title}. {alert.body}")
        self.save_emergency()
        survey = self.surveyor.complete(finished.view)
        self.record_incident("EMERGENCY-STOP", alert.summary, finished.sample_before, survey)
        self.surveyed_at = self.published_at = NEVER

    def announce_emergency(self):
        emergency = self.last_emergency

        def mark_delivered():
            emergency["delivered"] = True
            self.save_emergency()

        self.notifier.announce(
            SimpleNamespace(title=emergency["title"], body=emergency["body"], urgency="critical"), mark_delivered,
        )

    def save_emergency(self):
        try:
            self.state_dir.save_emergency(self.last_emergency)
        except OSError as error:
            self.state_dir.log(f"emergency record not saved: {error}")

    def check_kernel_kills(self, sample, now, paused):
        count = sample.oom_kill_count
        if count is None:
            return
        if self.oom_kills_seen is not None and count > self.oom_kills_seen:
            since = (self.oom_checked_epoch or sample.epoch) - KERNEL_LOG_SLACK_SECONDS
            self.read_kernel_log(count - self.oom_kills_seen, since, KERNEL_LOG_ATTEMPTS, paused)
        self.oom_kills_seen, self.oom_checked_epoch = count, sample.epoch

        due = [retry for due_at, retry in self.kernel_log_retries if due_at <= now]
        self.kernel_log_retries = [entry for entry in self.kernel_log_retries if entry[0] > now]
        for retry in due:
            retry()

    def read_kernel_log(self, expected_count, since_epoch, attempts_left, paused):
        lines = []

        def report(_exit_code, _last_line):
            kills = [kill for kill in parse_kernel_log(lines) if (kill.pid, kill.name) not in self.reported_kills]
            if len(kills) < expected_count and attempts_left > 1:
                # The journal can lag behind the kernel.
                retry_at = self.clock() + KERNEL_LOG_RETRY_SECONDS
                self.kernel_log_retries.append((retry_at, lambda: self.read_kernel_log(
                    expected_count, since_epoch, attempts_left - 1, paused,
                )))
                return
            self.report_kernel_kills(kills[-expected_count:], expected_count, paused)

        try:
            self.commands.start(kernel_log_command(since_epoch), lines.append, report)
        except OSError:
            self.report_kernel_kills([], expected_count, paused)

    def report_kernel_kills(self, kills, expected_count, paused):
        if not kills:
            self.state_dir.log(f"the kernel OOM-killed {expected_count} processes; its log was not readable")
            self.notifier.announce(unexplained_kernel_kill_alert(expected_count))
            return
        kills_by_limit = {}
        for kill in kills:
            self.reported_kills.add((kill.pid, kill.name))
            kills_by_limit.setdefault(kill.limited_to, []).append(kill)
        for limited_to, group in kills_by_limit.items():
            alert = kernel_kill_alert(group)
            self.state_dir.log(f"{alert.title}. {alert.body}")
            if limited_to is None or not (paused or self.was_limit_just_reported(limited_to)):
                self.notifier.announce(alert)

    def was_limit_just_reported(self, limited_to):
        """A container that restarts and dies in a loop gets one alert per repeat interval."""
        now = self.clock()
        if now - self.limit_alerted_at.get(limited_to, NEVER) < self.config.REALERT_SECONDS:
            return True
        self.limit_alerted_at[limited_to] = now
        return False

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

    def record_incident(self, name, reason, sample, survey):
        try:
            self.state_dir.record_incident(name, reason, sample, survey, self.surveyor.own_uid)
        except OSError as error:
            self.state_dir.log(f"incident not recorded: {error}")

    def publish(self, state, now):
        try:
            self.state_dir.publish(state)
            self.published_at = now
        except OSError as error:
            self.state_dir.log(f"state not published: {error}")

    def sample_interval(self):
        if self.emergency.active:
            return EXIT_CHECK_SECONDS
        is_rising = self.raw_tier > self.tracker.settled
        if is_rising or max(self.raw_tier, self.tracker.settled) == CRITICAL:
            return self.config.ELEVATED_POLL_SECONDS
        return self.config.POLL_SECONDS

    def wait(self):
        """Sleeps until the next sample is due or the kernel reports a stall, serving alert clicks meanwhile."""
        interval = self.sample_interval()
        deadline = self.sampled_at + interval
        # A stall wakes us once per window; never sample faster than the elevated rate.
        earliest = self.sampled_at + min(interval, self.config.ELEVATED_POLL_SECONDS)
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
