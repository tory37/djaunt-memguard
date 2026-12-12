import os
import signal
import subprocess
import unittest
from types import SimpleNamespace

from memguard.candidates import find_candidates, protection_reason
from memguard.processes import CLOCK_TICKS_PER_SECOND, ProcessScanner
from memguard.reclaim import Refused, choose_until, reclaim_target_gb, terminate
from tests.fake_machine import CHROME_SCOPE, OWN_UID, PTS_0, SYSTEMD_USER_PID, UPTIME_SECONDS, FakeMachine

ONE_GB_IN_KB = 1048576


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)

    def candidates(self, between_scans=lambda: None):
        earlier = self.machine.scan()
        between_scans()
        later = self.machine.scan()
        later.taken_at = earlier.taken_at + 1
        self.table = later
        return find_candidates(earlier, later, self.machine.config(), OWN_UID)

    def test_only_idle_background_renderers_safe_first_then_largest(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_browsers_and_apps()
        self.machine.add_containers()
        found = [(candidate.pid, candidate.risk) for candidate in self.candidates()]
        self.assertEqual([
            (501, "SAFE"), (410, "SAFE"), (415, "SAFE"), (601, "RISKY"), (102, "RISKY"),
        ], found)

    def test_protection_reasons(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        self.machine.add_browsers_and_apps()
        self.machine.add_containers()
        self.candidates()
        expected = {
            120: "under a shell", 122: "under a shell", 140: "not a tab", 413: "not a tab", 414: "not a tab",
            411: "on screen", 502: "not a tab", 503: "not a tab", 702: "not your process", 703: "in a container",
        }
        for pid, reason in expected.items():
            self.assertIn(reason, protection_reason(self.table.get(pid), self.table, OWN_UID), pid)

    def test_a_renderer_under_a_terminal_shell_or_claude_is_protected(self):
        renderer = ["/opt/google/chrome/chrome --type=renderer"]
        self.machine.add(300, SYSTEMD_USER_PID, "zsh", ["-zsh"], tty=PTS_0)
        self.machine.add(301, 300, "chrome", renderer, mb=500, cgroup=CHROME_SCOPE)
        self.machine.add(310, SYSTEMD_USER_PID, "claude", ["claude"])
        self.machine.add(311, 310, "chrome", renderer, mb=500, cgroup=CHROME_SCOPE)
        self.machine.add(320, SYSTEMD_USER_PID, "ptyxis-agent", ["ptyxis-agent"])
        self.machine.add(321, 320, "chrome", renderer, mb=500, cgroup=CHROME_SCOPE)
        self.assertEqual([], self.candidates())

    def test_a_busy_renderer_is_skipped(self):
        command = ["/opt/google/chrome/chrome --type=renderer"]
        self.machine.add(501, SYSTEMD_USER_PID, "chrome", command, mb=500, cgroup=CHROME_SCOPE)

        def burn_cpu():
            self.machine.add(501, SYSTEMD_USER_PID, "chrome", command, mb=500, cgroup=CHROME_SCOPE,
                             cpu_ticks=CLOCK_TICKS_PER_SECOND // 2)

        self.assertEqual([], self.candidates(burn_cpu))

    def test_one_scan_alone_never_yields_a_candidate(self):
        self.machine.add_browsers_and_apps()
        table = self.machine.scan()
        self.assertEqual([], find_candidates(table, table, self.machine.config(), OWN_UID))


class TerminateTest(unittest.TestCase):
    """The victim is a sleep this test starts; the fake /proc presents it as a Chrome tab."""

    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)
        self.victim = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.victim.wait)
        self.addCleanup(self.victim.kill)
        self.present_as_tab()
        earlier = self.machine.scan()
        self.listing = self.machine.scan()
        self.candidate, = find_candidates(earlier, self.listing, self.machine.config(), OWN_UID)
        self.signals = []

    def present_as_tab(self, **changes):
        tab = {"mb": 500, "cgroup": CHROME_SCOPE, **changes}
        self.machine.add(self.victim.pid, SYSTEMD_USER_PID, "chrome", ["/opt/google/chrome/chrome --type=renderer"], **tab)

    def terminate(self, **options):
        terminate(self.candidate, self.listing, ProcessScanner(self.machine.proc), self.machine.config(),
                  OWN_UID, **options)

    def record_signal(self, _pidfd, signal_number):
        self.signals.append(signal_number)

    def test_signals_the_process_that_was_listed(self):
        self.terminate()
        self.assertEqual(-signal.SIGTERM, self.victim.wait(timeout=5))

    def test_refuses_a_recycled_pid(self):
        self.present_as_tab(age=UPTIME_SECONDS // 4)
        with self.assertRaisesRegex(Refused, "different process"):
            self.terminate(send_signal=self.record_signal)
        self.assertEqual([], self.signals)

    def test_refuses_a_tab_that_is_no_longer_a_candidate(self):
        self.present_as_tab(mb=1)
        with self.assertRaisesRegex(Refused, "no longer a candidate: too small"):
            self.terminate(send_signal=self.record_signal)
        self.assertEqual([], self.signals)

    def test_refuses_a_process_that_exited(self):
        self.victim.kill()
        self.victim.wait()
        with self.assertRaisesRegex(Refused, "no longer exists"):
            self.terminate(send_signal=self.record_signal)
        self.assertFalse(os.path.exists(f"/proc/{self.victim.pid}"))


class TargetTest(unittest.TestCase):
    config = SimpleNamespace(WARN_AVAILABLE_PCT=12, RECLAIM_MARGIN_PCT=5, RECLAIM_FLOOR_GB=1)

    def target(self, available_pct, safe_gb):
        return round(reclaim_target_gb(available_pct, 16, safe_gb, self.config), 2)

    def test_target(self):
        self.assertEqual(1.0, self.target(40, 50), "healthy: the floor")
        self.assertEqual(1.76, self.target(6, 50), "critical: back to 17%")
        self.assertEqual(0.4, self.target(6, 0.4), "capped at what safe tabs hold")
        self.assertEqual(0.0, self.target(6, 0), "nothing available")

    def test_choice_stops_at_the_target_and_never_takes_risky(self):
        candidates = [
            SimpleNamespace(pid=pid, kb=ONE_GB_IN_KB, risk=risk)
            for pid, risk in ((11, "SAFE"), (12, "SAFE"), (13, "RISKY"), (14, "SAFE"))
        ]
        self.assertEqual([11, 12], [chosen.pid for chosen in choose_until(candidates, 1.5)])
        self.assertEqual([11, 12, 14], [chosen.pid for chosen in choose_until(candidates, 99)])
        self.assertEqual([], choose_until(candidates, 0))
