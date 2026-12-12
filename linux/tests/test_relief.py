import unittest
from types import SimpleNamespace

from memguard.relief import run_relief
from tests.fake_machine import FakeMachine

ONE_GB = 1024**3


class ReliefTest(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)
        self.log = []

    def add_app(self, unit, anon_bytes, usage_usec=1000):
        self.machine.write(f"app.slice/{unit}/cpu.stat", f"usage_usec {usage_usec}\n")
        self.machine.write(f"app.slice/{unit}/memory.stat", f"anon {anon_bytes}\nfile 1\n")
        self.machine.write(f"app.slice/{unit}/memory.reclaim", "")

    def reclaim_request(self, unit):
        with open(f"{self.machine.root}/app.slice/{unit}/memory.reclaim", encoding="utf-8") as reclaim_file:
            return reclaim_file.read()

    def relieve(self, swap_free_pct=90, sleep=lambda _seconds: None):
        return run_relief(
            self.machine.config(), self.log.append, f"{self.machine.root}/app.slice",
            lambda: SimpleNamespace(swap_free_pct=swap_free_pct), sleep,
        )

    def test_compresses_idle_apps_and_leaves_busy_ones(self):
        self.add_app("app-gnome-org.mozilla.firefox-1.scope", ONE_GB)
        self.add_app("app-com.microsoft.VSCode-2.scope", ONE_GB)
        self.add_app("gnome-software.service", ONE_GB)

        def code_is_busy(_seconds):
            self.machine.write("app.slice/app-com.microsoft.VSCode-2.scope/cpu.stat", "usage_usec 900000\n")

        self.relieve(sleep=code_is_busy)
        self.assertIn("swappiness=max", self.reclaim_request("app-gnome-org.mozilla.firefox-1.scope"))
        self.assertEqual("", self.reclaim_request("app-com.microsoft.VSCode-2.scope"))
        self.assertEqual("", self.reclaim_request("gnome-software.service"))

    def test_skipped_without_room_in_swap(self):
        self.add_app("app-gnome-org.mozilla.firefox-1.scope", ONE_GB)
        for swap_free_pct, reason in ((25, "swap nearly full"), (None, "no swap")):
            self.assertIn(reason, self.relieve(swap_free_pct))
        self.assertEqual("", self.reclaim_request("app-gnome-org.mozilla.firefox-1.scope"))
