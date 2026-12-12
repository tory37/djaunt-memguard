import json
import os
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

NOTIFY_STUB = """#!{python}
import sys
with open({calls!r}, "a") as calls:
    calls.write("\\x1f".join(sys.argv[1:]) + "\\n")
if "--print-id" in sys.argv:
    print(77, flush=True)
if {click!r} and any(option.startswith("--action=") for option in sys.argv):
    print("reclaim", flush=True)
"""


class DaemonTest(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        self.machine.add_browsers_and_apps()
        self.calls_file = f"{self.machine.root}/notify-calls"
        self.install_notify_stub(click=False)
        path_patch = mock.patch.dict(os.environ, {"PATH": f"{self.machine.root}/bin:{os.environ['PATH']}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)
        self.now = 1000.0
        config = self.machine.config()
        scanner = ProcessScanner(self.machine.proc)
        self.state_dir = StateDir(self.machine.state)
        self.daemon = Daemon(
            self.state_dir, config, Surveyor(config, scanner, self.machine.sessions, OWN_UID),
            lambda: read_sample(self.machine.proc, self.machine.sys), lambda: self.now,
        )

    def install_notify_stub(self, click):
        stub = NOTIFY_STUB.format(python=sys.executable, calls=self.calls_file, click=click)
        self.machine.write("bin/notify-send", stub)
        os.chmod(f"{self.machine.root}/bin/notify-send", 0o755)

    def tick(self, seconds, available_pct):
        self.now += seconds
        self.machine.set_memory(available_pct)
        self.daemon.tick()

    def notifications(self, expected_count):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.daemon.poll_events(0.05, watch_stalls=False)
            if not self.daemon.commands.running and os.path.exists(self.calls_file):
                with open(self.calls_file, encoding="utf-8") as calls:
                    sent = [line.rstrip("\n").split("\x1f") for line in calls]
                if len(sent) >= expected_count:
                    return sent
        self.fail(f"expected {expected_count} notifications")

    def test_the_incident_alerts_on_the_second_sample_and_names_gradle(self):
        self.tick(5, 40)
        self.tick(5, 6.1)
        self.assertFalse(os.path.exists(self.calls_file))
        self.tick(1, 6.1)
        sent, = self.notifications(1)
        self.assertIn("--urgency=critical", sent)
        self.assertIn("Gradle and Kotlin daemons, 3.4 GB. Run ./gradlew --stop", sent[-1])
        self.assertTrue(any(option.startswith("--action=reclaim=Free about 0.7 GB") for option in sent), sent)
        self.assertEqual(1, len(os.listdir(self.state_dir.incident_dir)))

    def test_only_a_click_starts_a_reclaim_and_it_runs_through_the_cli(self):
        self.install_notify_stub(click=True)
        self.tick(5, 40)
        with mock.patch.object(self.daemon, "run_cli") as run_cli:
            self.tick(5, 6.1)
            self.tick(1, 6.1)
            run_cli.assert_not_called()
            self.notifications(1)
            run_cli.assert_called_once()
        self.assertEqual(["reclaim", "--safe"], run_cli.call_args.args[0])

    def test_an_old_notify_send_still_gets_a_plain_alert(self):
        self.machine.write("bin/notify-send", f"""#!/bin/sh
case "$*" in *--print-id*) exit 1 ;; esac
printf '%s\\037' "$@" >> "{self.calls_file}"
""")
        self.tick(5, 10)
        self.tick(1, 10)
        sent, = self.notifications(1)
        self.assertIn("Memory getting tight", sent)

    def test_repeats_every_ten_minutes_and_replaces_the_previous_alert(self):
        self.tick(5, 10)
        self.tick(1, 10)
        self.notifications(1)
        self.tick(599, 10)
        self.assertEqual(1, len(self.notifications(1)))
        self.tick(1, 10)
        sent = self.notifications(2)
        self.assertEqual(2, len(sent))
        self.assertIn("--replace-id=77", sent[1])
        self.assertIn("--urgency=normal", sent[1])

    def test_pause_silences_alerts_but_keeps_publishing(self):
        self.state_dir.pause(60)
        self.tick(5, 6.1)
        self.tick(1, 6.1)
        self.assertFalse(self.daemon.commands.running)
        self.assertFalse(os.path.exists(self.calls_file))
        self.assertTrue(self.state_dir.read_published()["paused"])

    def test_published_state_is_valid_json(self):
        self.tick(5, 40)
        with open(self.state_dir.state_json, encoding="utf-8") as state_file:
            state = json.load(state_file)
        self.assertEqual((0, "OK", 40.0), (state["tier"], state["tier_name"], state["free_pct"]))
        self.assertIsNone(state["compressor_gb"])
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
        self.notifications(1)

    def test_rising_reading_is_resampled_after_a_second(self):
        self.tick(5, 6.1)
        waits = []

        def advance_clock(timeout, watch_stalls):
            waits.append(timeout)
            self.now += timeout

        with mock.patch.object(self.daemon, "poll_events", advance_clock):
            self.daemon.wait()
            self.tick(0, 6.1)
            self.daemon.wait()
        self.assertEqual([1, 5], [round(timeout) for timeout in waits])
        self.notifications(1)

    def test_a_stall_wakes_early_but_never_faster_than_once_a_second(self):
        self.tick(5, 40)
        sampled_at = self.now

        def stall_then_sleep(timeout, watch_stalls):
            self.now += 0.01 if watch_stalls else timeout
            return watch_stalls

        with mock.patch.object(self.daemon, "poll_events", stall_then_sleep):
            self.daemon.wait()
        self.assertAlmostEqual(1.0, self.now - sampled_at)
