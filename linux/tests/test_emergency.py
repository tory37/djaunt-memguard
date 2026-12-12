import os
from types import SimpleNamespace
from unittest import TestCase, mock

from memguard.emergency import brink_reason
from tests.test_daemon import DaemonTestCase

FULL_SWAP = {"swap_free_kb": 100_000}


class BrinkRuleTest(TestCase):
    config = SimpleNamespace(
        EMERGENCY_AVAILABLE_PCT=5, EMERGENCY_STALL_PCT=30, EMERGENCY_FLOOR_AVAILABLE_PCT=2, EMERGENCY_SWAP_FREE_PCT=5,
    )

    def is_brink(self, available_pct, stall_pct, swap_free_pct):
        sample = SimpleNamespace(available_pct=available_pct, available_gb=0.5, swap_free_pct=swap_free_pct)
        return brink_reason(sample, stall_pct, self.config) is not None

    def test_rules(self):
        cases = [
            ("low memory and stalled", 5, 30, 50, True),
            ("low memory, not stalled", 3, 29, 50, False),
            ("stalled, a container at its own limit", 40, 100, 50, False),
            ("just above the line, fully stalled", 5.1, 100, 0, False),
            ("nothing left and swap full", 2, 0, 5, True),
            ("nothing left, swap has room", 2, 0, 50, False),
            ("nothing left and no swap at all", 2, 0, None, True),
            ("low memory, no swap, not stalled", 3, 0, None, False),
            ("no PSI, only the second rule applies", 4, None, 50, False),
            ("no PSI, nothing left, swap full", 1, None, 0, True),
        ]
        for name, available_pct, stall_pct, swap_free_pct, expected in cases:
            self.assertEqual(expected, self.is_brink(available_pct, stall_pct, swap_free_pct), name)


class EmergencyStopTest(DaemonTestCase):
    def setUp(self):
        super().setUp()
        self.machine.add_editor_and_terminal_work()
        self.machine.add_browsers_and_apps()
        self.machine.add_leaking_dev_server()
        self.signaller.on_exit = lambda: self.memory.update(available_pct=51)

    def reach_the_brink(self):
        self.tick(5, 40)
        self.tick(5, 3, stall_pct=80)
        self.tick(1, stall_pct=80)

    def finish(self):
        while self.daemon.emergency.active:
            self.tick(0.25)

    def emergency_notification(self):
        def stops():
            return [sent for sent in self.recorded() if sent[-2].startswith("Stopped ")]

        self.wait_for(stops, "expected an emergency alert")
        return stops()[0]

    def test_needs_two_samples_in_a_row(self):
        self.tick(5, 40)
        self.tick(5, 3, stall_pct=80)
        self.assertEqual([], self.events)
        self.tick(1, 40)
        self.tick(5, 3, stall_pct=80)
        self.assertEqual([], self.events)
        self.tick(1, stall_pct=80)
        self.assertNotEqual([], self.events)

    def test_ends_the_leaking_dev_server_first_and_no_shell(self):
        self.machine.add_gradle()
        self.reach_the_brink()
        self.assertEqual({("SIGTERM", 800), ("SIGTERM", 802)}, set(self.events))

    def test_signals_before_it_forks_or_writes(self):
        self.tick(5, 40)
        self.tick(5, 3, stall_pct=80)
        order = self.events
        real_open = open

        def recording_open(path, mode="r", *arguments, **options):
            if mode[0] in "wa":
                order.append(("WRITE", str(path)))
            return real_open(path, mode, *arguments, **options)

        self.now += 1
        self.full_stall_usec += 800_000
        self.machine.set_memory(full_stall_usec=self.full_stall_usec, **self.memory)
        with mock.patch("builtins.open", recording_open), \
                mock.patch("subprocess.Popen", side_effect=lambda *_, **__: order.append(("FORK", ""))):
            self.daemon.tick()
        kinds = [kind for kind, _ in order]
        self.assertEqual(["SIGTERM", "SIGTERM"], kinds[:2])
        self.assertIn("WRITE", kinds)

    def test_kills_after_two_seconds_if_it_ignores_the_request(self):
        self.signaller.ignores_term = {802}
        self.reach_the_brink()
        self.events.clear()
        self.tick(1.9)
        self.assertEqual([], self.events)
        self.tick(0.2)
        self.assertEqual([("SIGKILL", 802)], self.events)

    def test_a_recycled_pid_gets_no_signal(self):
        with mock.patch.object(self.daemon.surveyor.scanner, "start_ticks", return_value=1):
            self.reach_the_brink()
        self.assertEqual([], self.events)
        self.assertIsNone(self.daemon.emergency.active)

    def test_waits_and_measures_again_before_a_second_victim(self):
        self.machine.add_gradle()
        self.signaller.on_exit = lambda: None
        self.reach_the_brink()
        self.events.clear()
        self.finish()
        for _ in range(4):
            self.tick(1, stall_pct=80)
        self.assertEqual([], self.events, "memory needs time to come back")
        for _ in range(3):
            self.tick(1, stall_pct=80)
        self.assertEqual({140, 141, 142}, {pid for _, pid in self.events})

    def test_no_second_victim_once_memory_is_back(self):
        self.machine.add_gradle()
        self.reach_the_brink()
        self.events.clear()
        self.finish()
        for _ in range(20):
            self.tick(1)
        self.assertEqual([], self.events)

    def test_a_container_stall_with_spare_memory_never_triggers(self):
        for _ in range(10):
            self.tick(1, 40, stall_pct=100, psi=(100.0, 100.0))
        self.assertEqual([], self.events)

    def test_works_without_psi_and_without_swap(self):
        self.tick(5, 1.5, psi=None, swap_total_kb=0, swap_free_kb=0)
        self.tick(1)
        self.assertIn(("SIGTERM", 802), self.events)

    def test_can_be_turned_off(self):
        self.start_daemon(ENABLE_EMERGENCY_STOP=0)
        self.reach_the_brink()
        self.tick(1, stall_pct=80)
        self.assertEqual([], self.events)

    def test_stays_on_and_still_reports_while_paused(self):
        self.state_dir.pause(60)
        self.reach_the_brink()
        self.finish()
        self.assertIn(("SIGTERM", 802), self.events)
        self.emergency_notification()

    def test_says_what_it_did_why_and_what_next(self):
        self.reach_the_brink()
        self.finish()
        sent = self.emergency_notification()
        self.assertIn("--urgency=critical", sent)
        self.assertEqual("Stopped next-server so your machine wouldn't lock up", sent[-2])
        for part in (
            "only 3.0% of RAM was available (0.5 GB) and everything was stalled on memory 80% of the time",
            "It held 7.4 GB", "from 0.5 to 7.8 GB", "Start it again when ready",
        ):
            self.assertIn(part, sent[-1])

    def test_is_recorded_in_the_log_state_and_an_incident(self):
        self.reach_the_brink()
        self.finish()
        self.tick(1)
        with open(self.state_dir.log_file, encoding="utf-8") as log_file:
            self.assertIn("last-resort stop: ending next-server (pid", log_file.read())
        self.assertIn("next-server", self.state_dir.read_published()["last_emergency_stop"]["summary"])
        self.assertTrue(any(name.endswith("EMERGENCY-STOP.txt") for name in os.listdir(self.state_dir.incident_dir)))

    def test_later_alerts_never_close_it(self):
        self.tick(5, 40)
        self.tick(5, 6)
        self.tick(1, 6)
        self.notifications(1)
        self.tick(1, 3, stall_pct=80)
        self.tick(1, stall_pct=80)
        self.tick(1, stall_pct=80)
        self.finish()
        self.emergency_notification()
        self.tick(1, 40)
        self.tick(301, 40)
        self.wait_for(lambda: any(sent[-2] == "Memory recovered" for sent in self.recorded()), "expected recovery")
        self.wait_for(lambda: self.closed_titles() == ["Memory critical: act now"], "only the tier alert should close")
        self.assertNotIn("--wait", self.emergency_notification(), "nothing is left that could close it")

    def test_retries_until_it_is_shown_even_across_a_restart(self):
        self.machine.write("notify-broken", "")
        self.reach_the_brink()
        self.finish()
        self.wait_for(lambda: self.daemon.notifier.undelivered, "expected a failed delivery")
        self.assertFalse(self.state_dir.read_emergency()["delivered"])
        os.remove(self.broken_marker)
        self.start_daemon()
        with mock.patch("memguard.daemon.open_psi_trigger", return_value=None):
            self.daemon.start()
        self.emergency_notification()
        self.wait_for(lambda: self.state_dir.read_emergency()["delivered"], "expected it to be marked as shown")

    def test_retries_within_the_same_run(self):
        self.machine.write("notify-broken", "")
        self.reach_the_brink()
        self.finish()
        self.wait_for(lambda: self.daemon.notifier.undelivered, "expected a failed delivery")
        os.remove(self.broken_marker)
        self.tick(6)
        self.emergency_notification()


class KernelKillTest(DaemonTestCase):
    MACHINE_WIDE = """\
java invoked oom-killer: gfp_mask=0x140cca(GFP_HIGHUSER_MOVABLE|__GFP_COMP), order=0, oom_score_adj=200
oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=/,mems_allowed=0,global_oom,task_memcg=/user.slice/a.scope,task=java,pid=97308,uid=1000
Out of memory: Killed process 97308 (java) total-vm:9999kB, anon-rss:3355443kB, file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:1kB oom_score_adj:200
"""
    CONTAINER = """\
oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=x,mems_allowed=0,oom_memcg=/system.slice/docker-37ce1c195240.scope,task_memcg=/system.slice/docker-37ce1c195240.scope,task=node,pid=4242,uid=0
Memory cgroup out of memory: Killed process 4242 (node) total-vm:9999kB, anon-rss:524288kB, file-rss:0kB, shmem-rss:0kB, UID:0 pgtables:1kB oom_score_adj:0
"""

    def setUp(self):
        super().setUp()
        self.set_kernel_log(self.MACHINE_WIDE)

    def set_kernel_log(self, text):
        self.machine.write("kernel-log", text)
        self.machine.write("bin/journalctl", f'#!/bin/sh\ncat "{self.machine.root}/kernel-log"\n')
        os.chmod(f"{self.machine.root}/bin/journalctl", 0o755)

    def test_a_machine_wide_kill_is_blamed_on_linux(self):
        self.tick(5, 40, oom_kills=7)
        self.assertEqual([], self.daemon.commands.running, "kills from before the daemon started are not news")
        self.tick(5, 40, oom_kills=8)
        sent, = self.notifications(1)
        self.assertEqual("Linux killed java because memory ran out", sent[-2])
        self.assertIn("--urgency=critical", sent)
        self.assertIn("MemGuard did not do this. Ended: java (pid 97308, 3.2 GB)", sent[-1])

    def test_a_cut_off_process_name_is_cleaned_up(self):
        self.set_kernel_log(self.MACHINE_WIDE.replace("(java)", "(next-server (v1)").replace("task=java", "task=next-server (v1"))
        self.tick(5, 40, oom_kills=0)
        self.tick(5, 40, oom_kills=1)
        sent, = self.notifications(1)
        self.assertEqual("Linux killed next-server because memory ran out", sent[-2])

    def test_a_container_limit_is_told_apart_and_does_not_repeat_for_each_restart(self):
        self.set_kernel_log(self.CONTAINER)
        self.tick(5, 40, oom_kills=0)
        self.tick(5, 40, oom_kills=1)
        sent, = self.notifications(1)
        self.assertEqual("Linux killed node in a Docker container", sent[-2])
        self.assertIn("your machine did not run out", sent[-1])
        self.set_kernel_log(self.CONTAINER.replace("4242", "4343"))
        self.tick(5, 40, oom_kills=2)
        self.wait_for(lambda: not self.daemon.commands.running, "the log should be read")
        self.assertEqual(1, len(self.notifications(1)))

    def test_an_unreadable_log_still_gets_an_alert(self):
        self.set_kernel_log("")
        self.tick(5, 40, oom_kills=0)
        self.tick(5, 40, oom_kills=1)
        for _ in range(4):
            self.wait_for(lambda: not self.daemon.commands.running, "the log should be read")
            self.tick(5, 40, oom_kills=1)
        self.assertEqual("Linux killed a process because memory ran out", self.notifications(1)[0][-2])

    def test_a_kill_while_the_daemon_was_down_is_reported_after_restart(self):
        self.tick(5, 40, oom_kills=0)
        self.start_daemon()
        self.tick(5, 40, oom_kills=1)
        self.assertEqual("Linux killed java because memory ran out", self.notifications(1)[0][-2])
