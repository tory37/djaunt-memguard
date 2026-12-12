import os
import subprocess
import sys
import unittest

from tests.fake_machine import FakeMachine


class InstallTest(unittest.TestCase):
    """Runs install and uninstall in a throwaway HOME with a systemctl that only records its arguments."""

    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)
        self.calls_file = f"{self.machine.root}/systemctl-calls"
        self.machine.write("bin/systemctl", f'#!/bin/sh\necho "$*" >> "{self.calls_file}"\n')
        os.chmod(f"{self.machine.root}/bin/systemctl", 0o755)
        self.home = f"{self.machine.root}/home"
        self.unit = f"{self.home}/.config/systemd/user/djaunt-memguard.service"
        self.link = f"{self.home}/.local/bin/djt-memguard"

    def run_cli(self, command):
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "djt-memguard")
        environment = {"HOME": self.home, "PATH": f"{self.machine.root}/bin:/usr/bin:/bin"}
        return subprocess.run([sys.executable, cli, command], env=environment, check=True, capture_output=True, text=True).stdout

    def test_install_is_idempotent_and_uninstall_reverses_it(self):
        self.run_cli("install")
        self.assertIn("already points here", self.run_cli("install"))
        with open(self.unit, encoding="utf-8") as unit:
            self.assertIn("Restart=always", unit.read())
        self.assertTrue(os.path.exists(self.link))
        self.run_cli("uninstall")
        self.assertFalse(os.path.exists(self.unit))
        self.assertFalse(os.path.lexists(self.link))
        self.assertIn("is not installed", self.run_cli("uninstall"))
        with open(self.calls_file, encoding="utf-8") as calls:
            self.assertIn("--user disable --now djaunt-memguard.service", calls.read())

    def test_someone_elses_command_is_left_alone(self):
        self.machine.write("home/.local/bin/djt-memguard", "theirs")
        self.assertIn("it is not ours", self.run_cli("install"))
        self.run_cli("uninstall")
        with open(self.link, encoding="utf-8") as link:
            self.assertEqual("theirs", link.read())
