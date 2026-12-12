import unittest
from types import SimpleNamespace

from memguard.probe import SwapGrowth, read_sample
from memguard.tier import CRITICAL, OK, WARN, TierTracker, evaluate_raw_tier
from tests.fake_machine import FakeMachine


class RawTierTest(unittest.TestCase):
    def setUp(self):
        self.machine = FakeMachine()
        self.addCleanup(self.machine.remove)

    def tier(self, growth=0.0, **memory):
        self.machine.set_memory(**memory)
        sample = read_sample(self.machine.proc, self.machine.sys)
        sample.swap_growth_gb_per_min = growth
        return evaluate_raw_tier(sample, self.machine.config())

    def test_the_incident_that_froze_the_machine_is_critical(self):
        tier, reason = self.tier(available_pct=6.1)
        self.assertEqual(CRITICAL, tier)
        self.assertIn("only 6.1% of RAM available (0.9 GB)", reason)

    def test_available_memory_boundaries(self):
        self.assertEqual(CRITICAL, self.tier(available_pct=6.9)[0])
        self.assertEqual(WARN, self.tier(available_pct=7.1)[0])
        self.assertEqual(WARN, self.tier(available_pct=11.9)[0])
        self.assertEqual(OK, self.tier(available_pct=12.1)[0])

    def test_pressure_stalls(self):
        self.assertEqual(WARN, self.tier(available_pct=40, psi=(10.0, 0.0))[0])
        self.assertEqual(CRITICAL, self.tier(available_pct=40, psi=(30.0, 10.0))[0])

    def test_full_swap_is_critical_only_when_memory_is_also_short(self):
        self.assertEqual(CRITICAL, self.tier(available_pct=14, swap_free_kb=800_000)[0])
        self.assertEqual(OK, self.tier(available_pct=40, swap_free_kb=0)[0])

    def test_swap_growth_never_exceeds_warn(self):
        self.assertEqual(WARN, self.tier(growth=50, available_pct=40)[0])

    def test_missing_psi_swap_and_zram_degrade_to_available_memory(self):
        self.assertEqual(OK, self.tier(available_pct=40, swap_total_kb=0, swap_free_kb=0, psi=None)[0])
        self.assertEqual(CRITICAL, self.tier(available_pct=6.1, swap_total_kb=0, swap_free_kb=0, psi=None)[0])
        sample = read_sample(self.machine.proc, self.machine.sys)
        self.assertEqual((None, None, None, None), (
            sample.psi_some_avg10, sample.psi_full_avg10, sample.swap_free_pct, sample.zram_ram_gb,
        ))

    def test_zram_cost_is_read_from_mm_stat(self):
        self.machine.set_memory(40, zram_bytes=2 * 1024**3)
        self.assertEqual(2.0, read_sample(self.machine.proc, self.machine.sys).zram_ram_gb)


class TierTrackerTest(unittest.TestCase):
    def setUp(self):
        self.tracker = TierTracker(SimpleNamespace(ESCALATE_AFTER=2, DEESCALATE_SECONDS=300))

    def test_escalates_on_the_second_consecutive_sample(self):
        self.assertFalse(self.tracker.update(CRITICAL, 0))
        self.assertEqual(OK, self.tracker.settled)
        self.assertTrue(self.tracker.update(CRITICAL, 1))
        self.assertEqual(CRITICAL, self.tracker.settled)

    def test_one_spike_does_not_escalate(self):
        for second, raw_tier in enumerate([WARN, OK, WARN, OK]):
            self.assertFalse(self.tracker.update(raw_tier, second))
        self.assertEqual(OK, self.tracker.settled)

    def test_deescalates_after_five_calm_minutes_however_often_it_samples(self):
        self.tracker.settled = CRITICAL
        for second in range(10, 310):
            self.assertFalse(self.tracker.update(OK, second))
        self.assertTrue(self.tracker.update(OK, 310))
        self.assertEqual(OK, self.tracker.settled)

    def test_a_relapse_restarts_the_calm_period(self):
        self.tracker.settled = WARN
        self.tracker.update(OK, 0)
        self.tracker.update(WARN, 299)
        self.tracker.update(OK, 300)
        self.assertFalse(self.tracker.update(OK, 599))
        self.assertTrue(self.tracker.update(OK, 600))

    def test_deescalates_only_to_the_worst_tier_seen_while_calm(self):
        self.tracker.settled = CRITICAL
        self.tracker.update(WARN, 0)
        self.assertTrue(self.tracker.update(OK, 300))
        self.assertEqual(WARN, self.tracker.settled)


class SwapGrowthTest(unittest.TestCase):
    def test_rate_needs_a_full_window_of_history(self):
        growth = SwapGrowth(window_seconds=30)
        self.assertEqual(0.0, growth.update(0, 1.0))
        self.assertEqual(0.0, growth.update(20, 2.0))
        self.assertAlmostEqual(3.0, growth.update(30, 2.5))

    def test_rate_uses_recent_history_only(self):
        growth = SwapGrowth(window_seconds=30)
        for second in range(0, 120, 5):
            rate = growth.update(second, 1.0 if second < 60 else 2.0)
        self.assertEqual(0.0, rate)
