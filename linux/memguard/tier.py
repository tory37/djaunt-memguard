"""Turns samples into a stable OK / WARN / CRITICAL tier."""

OK, WARN, CRITICAL = 0, 1, 2
TIER_NAMES = ("OK", "WARN", "CRITICAL")


def evaluate_raw_tier(sample, config):
    """Returns (tier, reason) for one sample. Signals the kernel lacks are None and never match."""
    available = f"{sample.available_pct:.1f}% of RAM available ({sample.available_gb:.1f} GB)"
    psi_some, psi_full = sample.psi_some_avg10, sample.psi_full_avg10

    if sample.available_pct <= config.CRIT_AVAILABLE_PCT:
        return CRITICAL, f"only {available}"
    if psi_full is not None and psi_full >= config.CRIT_PSI_FULL_AVG10:
        return CRITICAL, f"everything stalled on memory {psi_full:.0f}% of the last 10 s"
    if (
        sample.swap_free_pct is not None
        and sample.swap_free_pct <= config.CRIT_SWAP_FREE_PCT
        and sample.available_pct <= config.CRIT_SWAP_AVAILABLE_PCT
    ):
        return CRITICAL, f"swap nearly full ({sample.swap_free_gb:.1f} GB free) with {available}"

    if sample.available_pct <= config.WARN_AVAILABLE_PCT:
        return WARN, available
    if psi_some is not None and psi_some >= config.WARN_PSI_SOME_AVG10:
        return WARN, f"tasks stalled on memory {psi_some:.0f}% of the last 10 s"
    if sample.swap_growth_gb_per_min >= config.WARN_SWAP_GROWTH_GB_PER_MIN:
        return WARN, f"swap growing {sample.swap_growth_gb_per_min:.1f} GB/min"

    return OK, f"healthy, {available}"


class TierTracker:
    """Escalates on repeated samples, de-escalates on sustained calm."""

    def __init__(self, config, settled=OK):
        self.config = config
        self.settled = settled
        self.escalate_count = 0
        self.calm_since = None
        self.highest_calm_tier = OK

    def update(self, raw_tier, now):
        """Returns True when the settled tier changed."""
        if raw_tier > self.settled:
            self.calm_since = None
            self.escalate_count += 1
            if self.escalate_count < self.config.ESCALATE_AFTER:
                return False
            return self._settle(raw_tier)

        self.escalate_count = 0
        if raw_tier == self.settled:
            self.calm_since = None
            return False

        if self.calm_since is None:
            self.calm_since = now
            self.highest_calm_tier = raw_tier
        self.highest_calm_tier = max(self.highest_calm_tier, raw_tier)
        if now - self.calm_since < self.config.DEESCALATE_SECONDS:
            return False
        return self._settle(self.highest_calm_tier)

    def _settle(self, tier):
        self.settled = tier
        self.escalate_count = 0
        self.calm_since = None
        return True
