import contextlib
import io
import os
import signal
import subprocess
import unittest
from unittest import mock

from memguard.cli import Cli
from memguard.processes import ProcessScanner
from memguard.state import StateDir
from memguard.survey import Surveyor
from tests.fake_machine import (
    APP_SLICE, GRADLE_COMMAND, OWN_UID, PTS_0, SYSTEMD_USER_PID, USER_MANAGER, VSCODE_OWN_SCOPE, FakeMachine,
)

WRITER_SCOPE = f"{APP_SLICE}/app-gnome-org.libreoffice.LibreOffice-900.scope"
TERMINAL_SCOPE = f"{APP_SLICE}/app-gnome-org.gnome.Ptyxis-910.scope"


class StopTestCase(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)

    def look(self, **options):
        surveyor = Surveyor(self.machine.config(), ProcessScanner(self.machine.proc), self.machine.sessions, OWN_UID, **options)
        surveyor.look()
        surveyor.previous_table.taken_at -= 1
        return surveyor.look()

    def ranking(self, tabs_target_gb=99, **options):
        return [target.label for target in self.look(**options).choices.emergency_ranking(tabs_target_gb)]


class VictimChoiceTest(StopTestCase):
    def test_restartable_things_go_largest_first(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        self.machine.add_browsers_and_apps()
        self.machine.add_leaking_dev_server()
        self.assertEqual(
            ["next-server", "Gradle", "node server.js", "3 idle browser tabs"], self.ranking(),
        )

    def test_a_dev_server_that_outlived_its_terminal_is_not_mistaken_for_the_editor(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add(810, SYSTEMD_USER_PID, "next-server (v1", ["next-server (v16)"], mb=7475, cgroup=VSCODE_OWN_SCOPE)
        self.assertEqual("next-server", self.ranking()[0])

    def test_jobs_a_flatpak_editor_started_on_the_host_can_be_stopped(self):
        host = {"cgroup": f"{APP_SLICE}/flatpak-session-helper.service"}
        self.machine.add(850, SYSTEMD_USER_PID, "flatpak-session", ["/usr/libexec/flatpak-session-helper"], mb=900, **host)
        self.machine.add(851, 850, "zsh", ["/bin/zsh"], mb=900, tty=PTS_0, **host)
        self.machine.add(852, 851, "claude", ["claude"], mb=900, tty=PTS_0, **host)
        self.machine.add(853, 851, "next-server (v1", ["next-server (v16)"], mb=7146, tty=PTS_0, **host)
        self.machine.add(854, 850, "node", ["node", "watch.js"], mb=600, **host)
        self.machine.add(855, SYSTEMD_USER_PID, "node", ["node", "orphan.js"], mb=500, **host)
        self.assertEqual(["next-server", "node watch.js", "node orphan.js"], self.ranking())

    def test_gradle_and_its_kotlin_daemon_count_as_one(self):
        self.machine.add_gradle()
        gradle, = self.look().choices.emergency_ranking(0)
        self.assertEqual([140, 141, 142], sorted(process.pid for process in gradle.processes))

    def test_apps_only_when_nothing_restartable_is_large_enough_and_unsaved_work_last(self):
        self.machine.add_browsers_and_apps()
        self.machine.add(900, SYSTEMD_USER_PID, "soffice.bin", ["soffice.bin"], mb=5000, cgroup=WRITER_SCOPE)
        self.assertEqual(["3 idle browser tabs"], self.ranking())
        self.assertEqual(["Firefox", "Chrome", "Discord", "LibreOffice"], self.ranking(tabs_target_gb=0))

    def test_an_app_is_asked_through_its_main_process(self):
        self.machine.add_browsers_and_apps()
        firefox = self.look().choices.emergency_ranking(0)[0]
        self.assertEqual([400], [process.pid for process in firefox.first_wave])

    def test_an_editor_that_hosts_terminals_gives_only_its_language_servers(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.remove_process(111)
        self.assertEqual([], self.ranking())
        server = ["/usr/share/code/code", "/usr/share/code/resources/app/extensions/ts/tsserver.js"]
        self.machine.add(104, 103, "code", server, mb=2000, cgroup=VSCODE_OWN_SCOPE)
        target, = self.look().choices.emergency_ranking(0)
        self.assertEqual(("VS Code language servers", [104]), (target.label, [process.pid for process in target.processes]))

    def test_nothing_eligible(self):
        self.machine.add_containers()
        self.assertEqual([], self.ranking())

    def test_the_allowed_set_limits_every_choice(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        self.machine.add_browsers_and_apps()
        only_one = self.look(admits=lambda process: process.pid == 111)
        self.assertEqual([[111]], [
            [process.pid for process in target.processes] for target in only_one.choices.emergency_ranking(99)
        ])


class NeverListTest(StopTestCase):
    def test_every_entry(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_containers()
        session = f"{USER_MANAGER}/session.slice/x.service"
        shell_job = {"mb": 900, "tty": PTS_0}
        protected = [
            (900, SYSTEMD_USER_PID, "gnome-shell", {"cgroup": session}),
            (901, SYSTEMD_USER_PID, "Xwayland", {}),
            (902, SYSTEMD_USER_PID, "pipewire", {}),
            (903, SYSTEMD_USER_PID, "dbus-broker", {}),
            (904, SYSTEMD_USER_PID, "xdg-desktop-por", {}),
            (905, SYSTEMD_USER_PID, "anything", {"cgroup": session}),
            (906, SYSTEMD_USER_PID, "evolution", {"cgroup": f"{APP_SLICE}/evolution-source-registry.service"}),
            (907, SYSTEMD_USER_PID, "ptyxis", {"cgroup": TERMINAL_SCOPE}),
            (908, 110, "tmux: server", shell_job),
            (909, 110, "nvim", shell_job),
            (910, 110, "ssh", shell_job),
            (911, 110, "postgres", {**shell_job, "uid": 999}),
            (912, 110, "root-thing", {**shell_job, "uid": 0}),
        ]
        for pid, ppid, comm, options in protected:
            self.machine.add(pid, ppid, comm, **{"mb": 900, **options})
        self.machine.add(913, 110, "python3", ["python3", "/x/linux/bin/djt-memguardd"], **shell_job)
        self.machine.add(os.getpid(), 110, "python3", ["python3"], **shell_job)
        view = self.look()
        existing = [1, SYSTEMD_USER_PID, 100, 103, 110, 120, 130, 702, 703, 710]
        pids = [*existing, *(pid for pid, *_ in protected), 913, os.getpid()]
        chosen = {process.pid for target in view.choices.restartable() + view.choices.apps for process in target.processes}
        for pid in pids:
            self.assertIsNotNone(view.rules.never_reason(view.table.get(pid)), pid)
            self.assertNotIn(pid, chosen)

    def test_the_pty_host_is_protected_for_its_terminals_only(self):
        self.machine.add_editor_and_terminal_work()
        view = self.look()
        self.assertIn("terminals or claude", view.rules.never_reason(view.table.get(103)))
        self.assertIsNone(view.rules.never_reason(view.table.get(111)))

    def test_a_claude_session_run_from_its_versioned_binary_is_protected(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add(830, 110, "2.1.346", ["/home/x/.local/share/claude/versions/2.1.346", "--resume"], mb=900,
                         cgroup=VSCODE_OWN_SCOPE)
        view = self.look()
        self.assertEqual("a claude session", view.rules.never_reason(view.table.get(830)))

    def test_a_script_shell_does_not_protect_the_job_around_it(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_leaking_dev_server()
        view = self.look()
        self.assertIsNone(view.rules.never_reason(view.table.get(800)))
        self.assertEqual("a shell", view.rules.never_reason(view.table.get(801)))

    def test_a_browser_started_from_a_terminal_is_not_a_dev_job(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add(820, 110, "firefox", ["/usr/lib64/firefox/firefox"], mb=3000, tty=PTS_0, cgroup=VSCODE_OWN_SCOPE)
        self.assertNotIn("firefox", self.ranking())


class StopCommandTest(StopTestCase):
    """The only real process signalled here is a sleep that the test starts itself."""

    def setUp(self):
        super().setUp()
        self.machine.add_editor_and_terminal_work()
        self.victim = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.victim.wait)
        self.addCleanup(self.victim.kill)
        self.add_victim()
        self.cli = Cli.__new__(Cli)
        self.cli.state_dir = StateDir(self.machine.state)
        self.cli.config = self.machine.config(IDLE_SAMPLE_SECONDS=0.01)
        self.cli.surveyor = Surveyor(
            self.cli.config, ProcessScanner(self.machine.proc), self.machine.sessions, OWN_UID,
            admits=lambda process: process.pid == self.victim.pid,
        )

    def add_victim(self, **options):
        self.machine.add(self.victim.pid, SYSTEMD_USER_PID, "java", GRADLE_COMMAND, mb=3000, cgroup=VSCODE_OWN_SCOPE, **options)

    def run_stop(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.suppress(SystemExit):
            self.cli.stop(list(arguments))
        return output.getvalue()

    def identity(self):
        return f"{self.victim.pid}:{self.machine.scan().get(self.victim.pid).start_ticks}"

    def is_running(self):
        return self.victim.poll() is None

    def test_stop_gradle(self):
        self.assertIn("Stopped Gradle. It held about 2.9 GB.", self.run_stop("gradle"))
        self.assertEqual(-signal.SIGTERM, self.victim.wait(timeout=5))

    def test_stop_by_pid(self):
        self.run_stop(str(self.victim.pid))
        self.assertEqual(-signal.SIGTERM, self.victim.wait(timeout=5))

    def test_dry_run_signals_nothing(self):
        self.assertIn("would free about 2.9 GB", self.run_stop("gradle", "--dry-run"))
        self.assertIn("would stop", self.run_stop(str(self.victim.pid), "--dry-run"))
        self.assertTrue(self.is_running())

    def test_a_click_on_an_old_alert_refuses_a_recycled_pid(self):
        listed = self.identity()
        self.add_victim(age=50)
        self.assertIn("nothing was stopped", self.run_stop("gradle", "--only", listed))
        self.assertTrue(self.is_running())

    def test_a_click_made_for_an_idle_gradle_refuses_once_a_build_runs(self):
        self.machine.add(145, 110, "java", ["/jdk/bin/java", "org.gradle.wrapper.GradleWrapperMain"], mb=90)
        self.assertIn("build started since", self.run_stop("gradle", "--only", self.identity(), "--unless-building"))
        self.assertTrue(self.is_running())
        self.assertIn("a build is running and will fail", self.run_stop("gradle", "--only", self.identity()))
        self.assertEqual(-signal.SIGTERM, self.victim.wait(timeout=5))

    def test_refuses_a_protected_pid(self):
        with mock.patch("memguard.stopping.PidfdSignaller.send", side_effect=AssertionError("signalled")):
            for pid in ("120", "110", "103", str(SYSTEMD_USER_PID)):
                with self.assertRaises(SystemExit):
                    self.cli.stop([pid])

    def test_pause_says_the_last_resort_stays_on(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.cli.pause(["30"])
        self.assertIn("last-resort stop stays on", output.getvalue())
