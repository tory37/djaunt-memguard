import json
import os
import signal
import sys
import time
import unittest
from unittest import mock

from memguard.daemon import Daemon
from memguard.probe import read_sample
from memguard.processes import ProcessScanner
from memguard.state import StateDir
from memguard.survey import Surveyor
from tests.fake_machine import OWN_UID, FakeMachine

# Like notify-send: --wait stays until clicked or interrupted, and an interrupt closes the alert.
NOTIFY_STUB = """#!{python}
import os, signal, sys
def record(*fields):
    with open({calls!r}, "a") as calls:
        calls.write("\\x1f".join(fields) + "\\n")
title = sys.argv[-2]
def close(*_):
    record("CLOSED", title)
    sys.exit(0)
signal.signal(signal.SIGINT, close)
if os.path.exists({broken!r}):
    sys.exit(1)
record(*sys.argv[1:])
if "--wait" in sys.argv:
    if any(option.startswith("--action={click}=") for option in sys.argv):
        print("{click}", flush=True)
        sys.exit(0)
    signal.pause()
"""


def button_labels(sent):
    return [option.split("=", 2)[2] for option in sent if option.startswith("--action=")]


class FakeSignaller:
    """Stands in for pidfds. A signalled process leaves the fake machine unless it is stubborn."""

    def __init__(self, machine, events, on_exit=lambda: None):
        self.machine = machine
        self.events = events
        self.on_exit = on_exit
        self.ignores_term = set()
        self.exit_pipes = {}

    def open(self, process):
        read_end, self.exit_pipes[process.pid] = os.pipe()
        return read_end

    def send(self, process, _pidfd, signal_number):
        name = signal.Signals(signal_number).name
        self.events.append((name, process.pid))
        if name == "SIGTERM" and process.pid in self.ignores_term:
            return
        self.machine.remove_process(process.pid)
        os.close(self.exit_pipes.pop(process.pid))
        self.on_exit()


class DaemonTestCase(unittest.TestCase):
    """A daemon on a fake machine. Any attempt to signal a real process fails the test."""

    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)
        self.calls_file = f"{self.machine.root}/notify-calls"
        self.broken_marker = f"{self.machine.root}/notify-broken"
        self.install_notify_stub()
        for patch in (
            mock.patch.dict(os.environ, {"PATH": f"{self.machine.root}/bin:{os.environ['PATH']}"}),
            mock.patch("signal.pidfd_send_signal", side_effect=AssertionError("real signal")),
            mock.patch("os.pidfd_open", side_effect=AssertionError("real pidfd")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.events = []
        self.signaller = FakeSignaller(self.machine, self.events)
        self.now = 1000.0
        self.memory = {"available_pct": 40}
        self.full_stall_usec = 0
        self.state_dir = StateDir(self.machine.state)
        self.start_daemon()

    def start_daemon(self, **overrides):
        config = self.machine.config(**overrides)
        self.daemon = Daemon(
            self.state_dir, config,
            Surveyor(config, ProcessScanner(self.machine.proc), self.machine.sessions, OWN_UID),
            lambda: read_sample(self.machine.proc, self.machine.sys), lambda: self.now, self.signaller,
        )
        self.addCleanup(self.close_alerts, self.daemon)

    @staticmethod
    def close_alerts(daemon):
        for command in daemon.commands.running:
            command.process.kill()
            command.process.wait()
            command.process.stdout.close()

    def install_notify_stub(self, click="none"):
        self.machine.write("bin/notify-send", NOTIFY_STUB.format(
            python=sys.executable, calls=self.calls_file, click=click, broken=self.broken_marker,
        ))
        os.chmod(f"{self.machine.root}/bin/notify-send", 0o755)

    def tick(self, seconds, available_pct=None, stall_pct=0, **memory):
        if available_pct is not None:
            self.memory = {"available_pct": available_pct, **memory}
        self.now += seconds
        self.full_stall_usec += int(seconds * stall_pct * 10_000)
        self.machine.set_memory(full_stall_usec=self.full_stall_usec, **self.memory)
        self.daemon.tick()

    def recorded(self):
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file, encoding="utf-8") as calls:
            return [line.rstrip("\n").split("\x1f") for line in calls]

    def wait_for(self, condition, problem):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.daemon.poll_events(0.02, watch_stalls=False)
            if condition():
                return
        self.fail(f"{problem}: {self.recorded()}")

    def notifications(self, expected_count):
        """Alerts shown so far, once there are at least expected_count."""
        def shown():
            return [call for call in self.recorded() if call[0] != "CLOSED"]

        self.wait_for(lambda: len(shown()) >= expected_count, f"expected {expected_count} alerts")
        return shown()

    def closed_titles(self):
        return [call[1] for call in self.recorded() if call[0] == "CLOSED"]


class AlertsTest(DaemonTestCase):
    def setUp(self):
        super().setUp()
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        self.machine.add_browsers_and_apps()

    def test_the_incident_alerts_on_the_second_sample_with_three_choices(self):
        self.tick(5, 40)
        self.tick(5, 6.1)
        self.assertEqual([], self.recorded())
        self.tick(1, 6.1)
        sent, = self.notifications(1)
        self.assertIn("--urgency=critical", sent)
        self.assertIn("Gradle and Kotlin daemons, 3.4 GB. Run ./gradlew --stop", sent[-1])
        self.assertEqual(["Stop Gradle (3.4 GB)", "Free idle tabs (0.7 GB)", "Show everything"], button_labels(sent))
        self.assertEqual(1, len(os.listdir(self.state_dir.incident_dir)))

    def test_warn_offers_the_same_choices(self):
        self.tick(5, 40)
        self.tick(5, 19)
        self.tick(1, 19)
        sent, = self.notifications(1)
        self.assertIn("--urgency=normal", sent)
        self.assertNotIn("--transient", sent)
        self.assertEqual(3, len(button_labels(sent)))

    def test_choices_appear_only_when_they_apply(self):
        for pid in (140, 141, 142, 111, 410, 415, 501):
            self.machine.remove_process(pid)
        self.tick(5, 40)
        self.tick(5, 19)
        self.tick(1, 19)
        self.assertEqual(["Show everything"], button_labels(self.notifications(1)[0]))

    def test_a_running_build_is_named_on_the_button(self):
        self.machine.add(145, 110, "java", ["/jdk/bin/java", "org.gradle.wrapper.GradleWrapperMain", "build"], mb=90)
        self.tick(5, 19)
        self.tick(1, 19)
        self.assertEqual("Stop Gradle (3.4 GB, build running)", button_labels(self.notifications(1)[0])[0])

    def test_a_larger_dev_server_is_offered_instead_of_gradle(self):
        self.machine.add_leaking_dev_server()
        self.tick(5, 19)
        self.tick(1, 19)
        self.assertEqual("Stop next-server (7.4 GB)", button_labels(self.notifications(1)[0])[0])

    def test_critical_repeats_every_ten_minutes_and_closes_the_previous_alert(self):
        self.tick(5, 6.1)
        self.tick(1, 6.1)
        self.notifications(1)
        self.tick(599, 6.1)
        self.assertEqual(1, len(self.notifications(1)))
        self.tick(1, 6.1)
        self.notifications(2)
        self.wait_for(lambda: len(self.closed_titles()) == 1, "the first alert should close")

    def test_warn_does_not_nag_a_machine_that_sits_near_the_line(self):
        self.tick(5, 19.5)
        self.tick(1, 19.5)
        self.notifications(1)
        self.tick(600, 19)
        self.tick(5, 21)
        self.tick(301, 22)
        self.notifications(2)
        self.tick(5, 19.5)
        self.tick(1, 19.5)
        urgencies = [sent[1] for sent in self.notifications(3)]
        self.assertEqual(["--urgency=normal", "--urgency=low", "--urgency=low"], urgencies)

    def test_warn_interrupts_again_when_it_gets_clearly_worse_or_after_half_an_hour(self):
        self.tick(5, 19)
        self.tick(1, 19)
        self.notifications(1)
        self.tick(60, 17)
        self.assertEqual(1, len(self.notifications(1)))
        self.tick(60, 15.9)
        self.notifications(2)
        self.tick(1800, 15.9)
        self.assertEqual(["--urgency=normal"] * 3, [sent[1] for sent in self.notifications(3)])

    def click(self, name):
        self.install_notify_stub(click=name)
        self.tick(5, 40)
        with mock.patch.object(self.daemon, "run_cli") as run_cli:
            self.tick(5, 19)
            self.tick(1, 19)
            run_cli.assert_not_called()
            self.wait_for(lambda: run_cli.called, "the click should run the CLI")
        return run_cli.call_args.args[0]

    def test_a_click_on_stop_names_the_exact_processes(self):
        arguments = self.click("stop")
        self.assertEqual(["stop", "gradle", "--only"], arguments[:3])
        self.assertEqual({"140", "141", "142"}, {pair.split(":")[0] for pair in arguments[3].split(",")})
        self.assertIn("--unless-building", arguments)

    def test_a_click_on_tabs_reclaims(self):
        self.assertEqual(["reclaim", "--safe"], self.click("tabs"))

    def test_a_click_on_the_report_keeps_the_other_choices(self):
        self.assertEqual(["report", "--open"], self.click("report"))
        again = self.notifications(2)[1]
        self.assertIn("--urgency=low", again)
        self.assertEqual(3, len(button_labels(again)))

    def test_an_old_notify_send_still_gets_a_plain_alert(self):
        self.machine.write("bin/notify-send", f"""#!/bin/sh
case "$*" in *--wait*) exit 1 ;; esac
printf '%s\\037' "$@" >> "{self.calls_file}"
""")
        self.tick(5, 19)
        self.tick(1, 19)
        self.assertIn("Memory getting tight", self.notifications(1)[0])

    def test_pause_silences_alerts_but_keeps_publishing(self):
        self.state_dir.pause(60)
        self.tick(5, 6.1)
        self.tick(1, 6.1)
        self.assertFalse(self.daemon.commands.running)
        self.assertTrue(self.state_dir.read_published()["paused"])

    def test_published_state_is_valid_json(self):
        self.tick(5, 40)
        with open(self.state_dir.state_json, encoding="utf-8") as state_file:
            state = json.load(state_file)
        self.assertEqual((0, "OK", 40.0), (state["tier"], state["tier_name"], state["free_pct"]))
        self.assertIsNone(state["compressor_gb"])
        self.assertIsNone(state["last_emergency_stop"])
        self.assertEqual("gradle", state["owners"][0]["kind"])
        self.assertEqual("fix login", state["sessions"][0]["name"])

    def test_incidents_stay_bounded(self):
        for index in range(45):
            self.machine.write(f"state/incidents/20200101-{index:06d}-WARN.txt", "old")
        self.tick(5, 6.1)
        self.tick(1, 6.1)
        kept = sorted(os.listdir(self.state_dir.incident_dir))
        self.assertEqual(40, len(kept))
        self.assertTrue(kept[-1].endswith("-CRITICAL.txt"))

    def test_samples_every_second_while_rising_or_critical(self):
        for available_pct, interval in ((40, 5), (19, 1), (19, 5), (6.1, 1), (6.1, 1), (40, 1)):
            self.tick(5, available_pct)
            self.assertEqual(interval, self.daemon.sample_interval(), available_pct)

    def test_a_stall_wakes_early_but_never_faster_than_once_a_second(self):
        self.tick(5, 40)
        sampled_at = self.now

        def stall_then_sleep(timeout, watch_stalls):
            self.now += 0.01 if watch_stalls else timeout
            return watch_stalls

        with mock.patch.object(self.daemon, "poll_events", stall_then_sleep):
            self.daemon.wait()
        self.assertAlmostEqual(1.0, self.now - sampled_at)
