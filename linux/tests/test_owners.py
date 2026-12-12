import unittest

from memguard import identity
from memguard.culprits import biggest_owner_message, find_culprits, rolled_up
from memguard.owners import attribute_all, long_running_agent_children, owner_totals, read_sessions
from memguard.processes import ProcessScanner
from tests.fake_machine import GRADLE_COMMAND, SYSTEMD_USER_PID, VSCODE_OWN_SCOPE, FakeMachine

NOW_EPOCH = 2_000_000_000
KB_PER_MB = 1024


class OwnersTest(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)

    def totals(self):
        self.rows = attribute_all(self.machine.scan())
        owners = owner_totals(self.rows, read_sessions(self.machine.sessions), NOW_EPOCH)
        self.owners = owners
        return {(owner.kind, owner.label): (owner.kb // KB_PER_MB, owner.procs) for owner in owners}

    def findings(self):
        config = self.machine.config()
        leftovers = long_running_agent_children(self.rows, config.LONG_RUNNING_CHILD_HOURS)
        return find_culprits(self.owners, leftovers, config)

    def test_session_owns_its_mcp_servers_and_bash_calls(self):
        self.machine.add_editor_and_terminal_work()
        self.assertEqual((553, 5), self.totals()[("claude-session", "fix login")])
        session = next(owner for owner in self.owners if owner.kind == "claude-session")
        self.assertEqual((200 * KB_PER_MB, "idle", 259_200), (session.mcp_kb, session.status, session.idle_seconds))

    def test_both_vscode_scopes_merge_and_terminal_work_is_separate(self):
        self.machine.add_editor_and_terminal_work()
        totals = self.totals()
        self.assertEqual((440, 4), totals[("vscode", "VS Code")])
        self.assertEqual((905, 2), totals[("terminal", "VS Code terminals")])

    def test_reparented_gradle_is_its_own_owner_not_vscode(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add_gradle()
        totals = self.totals()
        self.assertEqual((3500, 3), totals[("gradle", "Gradle and Kotlin daemons")])
        self.assertEqual((440, 4), totals[("vscode", "VS Code")])
        self.assertTrue(any("./gradlew --stop" in finding for finding in self.findings()))
        self.assertIn("./gradlew --stop", biggest_owner_message(self.owners))

    def test_gradle_still_attached_to_its_session_is_still_reported(self):
        self.machine.add_editor_and_terminal_work()
        self.machine.add(150, 130, "java", GRADLE_COMMAND, mb=3000, cgroup=VSCODE_OWN_SCOPE)
        self.assertEqual((3553, 6), self.totals()[("claude-session", "fix login")])
        self.assertIn("some under claude session fix login", " ".join(self.findings()))
        self.assertIn('"fix login", 3.5 GB, mostly Gradle', biggest_owner_message(self.owners))

    def test_a_command_that_only_mentions_gradle_is_not_gradle(self):
        self.machine.add(160, SYSTEMD_USER_PID, "grep", ["grep", "GradleDaemon"], mb=1)
        self.assertNotIn(("gradle", "Gradle and Kotlin daemons"), self.totals())

    def test_containers(self):
        self.machine.add_containers()
        totals = self.totals()
        self.assertEqual((2070, 4), totals[("docker", "Docker containers")])
        self.assertEqual((57, 1), totals[("podman", "Podman containers")])

    def test_apps_and_browsers(self):
        self.machine.add_browsers_and_apps()
        totals = self.totals()
        self.assertEqual((1935, 8), totals[("browser", "Firefox")])
        self.assertEqual((1100, 4), totals[("browser", "Chrome")])
        self.assertEqual((401, 2), totals[("app", "Discord")])

    def test_orphaned_extension_server(self):
        command = ["/home/x/.vscode/extensions/ltex/jdk/bin/java", "-jar", "ltex.jar"]
        self.machine.add(170, SYSTEMD_USER_PID, "java", command, mb=2600, cgroup=VSCODE_OWN_SCOPE)
        self.assertEqual((2600, 1), self.totals()[("orphan", "Orphaned editor extension servers")])

    def test_leftover_bash_children_and_stale_sessions_are_findings(self):
        self.machine.add_editor_and_terminal_work()
        self.totals()
        findings = " ".join(self.findings())
        self.assertIn("still running after 24h: 1, holding 0.0 GB (pid 131)", findings)
        self.assertIn("1 sessions idle 2+ days", findings)

    def test_missing_session_files_fall_back_to_the_pid(self):
        self.machine.add(180, SYSTEMD_USER_PID, "claude", ["claude"], mb=100)
        self.machine.write("sessions/180.json", "not json")
        self.assertIn(("claude-session", "claude (pid 180)"), self.totals())
        self.assertEqual(-1, self.owners[0].idle_seconds)

    def test_sessions_roll_up_into_one_row(self):
        self.machine.add(180, SYSTEMD_USER_PID, "claude", ["claude"], mb=100)
        self.machine.add(181, SYSTEMD_USER_PID, "claude", ["claude"], mb=200)
        self.totals()
        self.assertEqual(("Claude sessions (2)", 300 * KB_PER_MB), (rolled_up(self.owners)[0].label, rolled_up(self.owners)[0].kb))

    def test_footprint_is_private_memory_plus_swap_not_rss(self):
        self.machine.add(190, SYSTEMD_USER_PID, "thing", mb=10, swap_mb=30)
        self.assertEqual(40 * KB_PER_MB, self.machine.scan().get(190).footprint_kb)

    def test_scanner_notices_a_reused_pid(self):
        scanner = ProcessScanner(self.machine.proc)
        self.machine.add(195, SYSTEMD_USER_PID, "java", ["/bin/java", "old"], age=5000)
        self.assertIn("old", scanner.scan().get(195).command)
        self.machine.add(195, SYSTEMD_USER_PID, "java", ["/bin/java", "new"], age=100)
        self.assertIn("new", scanner.scan().get(195).command)


class AppIdTest(unittest.TestCase):
    def test_unit_names(self):
        expected_ids = {
            "app-gnome-org.mozilla.firefox-15841.scope": "org.mozilla.firefox",
            "app-gnome-google\\x2dmessages-16540.scope": "google-messages",
            "app-flatpak-com.discordapp.Discord-57483081.scope": "com.discordapp.Discord",
            "app-com.microsoft.VSCode-8263.scope": "com.microsoft.VSCode",
            "app-gnome-solaar@autostart.service": "solaar",
            "gnome-software.service": "gnome-software",
            "dbus-:1.2-org.gnome.Identity@0.service": "org.gnome.Identity",
            "ptyxis-spawn-1234.scope": None,
        }
        for unit, app_id in expected_ids.items():
            self.assertEqual(app_id, identity.app_id_from_unit(unit), unit)
