"""The state directory: published state, pause flag, log, and incident snapshots."""
import json
import os
import time

from .candidates import protection_reason
from .culprits import is_stale, rolled_up, sessions_of
from .probe import KB_PER_GB, read_text_or_none
from .reclaim import reclaim_target_gb, safe_only, total_gb
from .tier import TIER_NAMES

INCIDENTS_TO_KEEP = 40
LOG_MAX_BYTES = 1_000_000
STATE_FRESH_SECONDS = 60
OWNERS_PUBLISHED = 8
CANDIDATES_PUBLISHED = 14
KB_PER_MB = 1024


def default_state_dir():
    return os.environ.get("MEMGUARD_STATE_DIR") or os.path.expanduser("~/.djaunt/memguard")


def boot_id():
    return (read_text_or_none("/proc/sys/kernel/random/boot_id") or "").strip()


def rounded(value, digits=2):
    return None if value is None else round(value, digits)


def target_for(sample, survey, config):
    safe_gb = total_gb(safe_only(survey.candidates))
    return reclaim_target_gb(sample.available_pct, sample.mem_total_gb, safe_gb, config)


def build_state(sample, tier, reason, survey, paused, config, last_emergency=None):
    return {
        "epoch": sample.epoch,
        "tier": tier,
        "tier_name": TIER_NAMES[tier],
        "reason": reason,
        "free_pct": rounded(sample.available_pct, 1),
        "available_gb": rounded(sample.available_gb),
        "mem_total_gb": rounded(sample.mem_total_gb),
        "psi_some_avg10": sample.psi_some_avg10,
        "psi_full_avg10": sample.psi_full_avg10,
        "swap_used_gb": rounded(sample.swap_used_gb),
        "swap_free_gb": rounded(sample.swap_free_gb),
        "swap_growth_gb_per_min": rounded(sample.swap_growth_gb_per_min),
        "compressor_gb": rounded(sample.zram_ram_gb),
        "paused": paused,
        "last_emergency_stop": last_emergency and {key: last_emergency[key] for key in ("epoch", "summary")},
        "oom_kills_seen": sample.oom_kill_count,
        "boot_id": boot_id(),
        "reclaimable_gb": rounded(total_gb(survey.candidates)),
        "reclaim_target_gb": rounded(target_for(sample, survey, config), 1),
        "owners": [
            {"kind": owner.kind, "label": owner.label, "gb": rounded(owner.kb / KB_PER_GB, 1), "procs": owner.procs}
            for owner in rolled_up(survey.owners)[:OWNERS_PUBLISHED]
        ],
        "sessions": [
            {
                "pid": session.owner_id, "name": session.label, "status": session.status,
                "idle_s": session.idle_seconds, "gb": rounded(session.kb / KB_PER_GB, 1),
                "mcp_gb": rounded(session.mcp_kb / KB_PER_GB, 1),
                "stale": is_stale(session, config.STALE_SESSION_DAYS),
            }
            for session in sessions_of(survey.owners)
        ],
        "findings": survey.findings,
        "candidates": [
            {"pid": candidate.pid, "mb": candidate.kb // KB_PER_MB, "app": candidate.app, "risk": candidate.risk}
            for candidate in survey.candidates[:CANDIDATES_PUBLISHED]
        ],
    }


class StateDir:
    def __init__(self, path=None):
        self.path = path or default_state_dir()
        os.makedirs(self.path, exist_ok=True)
        self.state_json = os.path.join(self.path, "state.json")
        self.log_file = os.path.join(self.path, "memguard.log")
        self.pause_file = os.path.join(self.path, "paused-until")
        self.lock_file = os.path.join(self.path, "daemon.lock")
        self.incident_dir = os.path.join(self.path, "incidents")
        self.emergency_file = os.path.join(self.path, "last-emergency.json")
        self.report_file = os.path.join(self.path, "report.txt")

    def log(self, message):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n"
        try:
            if os.path.exists(self.log_file) and os.path.getsize(self.log_file) > LOG_MAX_BYTES:
                os.replace(self.log_file, f"{self.log_file}.1")
            with open(self.log_file, "a", encoding="utf-8") as log:
                log.write(line)
        except OSError:
            pass

    def paused_until(self):
        """Epoch the pause ends at, or None when not paused."""
        try:
            with open(self.pause_file, encoding="utf-8") as pause:
                until = int(pause.read())
        except (OSError, ValueError):
            return None
        return until if until > time.time() else None

    def pause(self, minutes):
        with open(self.pause_file, "w", encoding="utf-8") as pause:
            pause.write(str(int(time.time() + minutes * 60)))

    def resume(self):
        if os.path.exists(self.pause_file):
            os.remove(self.pause_file)

    @staticmethod
    def _write_json(path, content):
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as json_file:
            json.dump(content, json_file, indent=2)
            json_file.write("\n")
        os.replace(temporary, path)

    @staticmethod
    def _read_json(path):
        try:
            with open(path, encoding="utf-8") as json_file:
                return json.load(json_file)
        except (OSError, ValueError):
            return None

    def publish(self, state):
        self._write_json(self.state_json, state)

    def read_published(self, max_age_seconds=STATE_FRESH_SECONDS):
        """The daemon's last state, or None when it is missing, broken, or old."""
        state = self._read_json(self.state_json)
        if not isinstance(state, dict) or "epoch" not in state:
            return None
        return state if 0 <= time.time() - state["epoch"] <= max_age_seconds else None

    def oom_kills_seen_this_boot(self):
        """Survives a daemon restart, so a kill that took the daemon down is still reported."""
        state = self.read_published(max_age_seconds=float("inf"))
        if not state or state.get("boot_id") != boot_id():
            return None, None
        return state.get("oom_kills_seen"), state["epoch"]

    def save_emergency(self, emergency):
        self._write_json(self.emergency_file, emergency)

    def read_emergency(self):
        return self._read_json(self.emergency_file)

    def record_incident(self, tier_name, reason, sample, survey, own_uid):
        os.makedirs(self.incident_dir, exist_ok=True)
        path = os.path.join(self.incident_dir, f"{time.strftime('%Y%m%d-%H%M%S')}-{tier_name}.txt")
        with open(path, "w", encoding="utf-8") as incident:
            incident.write("\n".join(incident_lines(tier_name, reason, sample, survey, own_uid)) + "\n")
        self.log(f"incident recorded: {path}")
        for old_name in sorted(os.listdir(self.incident_dir))[:-INCIDENTS_TO_KEEP]:
            os.remove(os.path.join(self.incident_dir, old_name))


def incident_lines(tier_name, reason, sample, survey, own_uid):
    candidate_pids = {candidate.pid for candidate in survey.candidates}
    largest = sorted(survey.table, key=lambda process: process.footprint_kb, reverse=True)[:25]
    yield "Djaunt MemGuard incident"
    yield f"when    {time.strftime('%Y-%m-%d %H:%M:%S')}"
    yield f"tier    {tier_name}"
    yield f"reason  {reason}"
    yield ""
    for key, value in vars(sample).items():
        yield f"{key:<24} {rounded(value)}"
    yield ""
    yield "=== by owner (private memory: RssAnon + VmSwap) ==="
    for owner in rolled_up(survey.owners)[:15]:
        yield f"{owner.kb / KB_PER_GB:9.2f} GB  {owner.kind:<16} {owner.label} ({owner.procs} procs)"
    yield ""
    yield "=== findings ==="
    yield from survey.findings
    yield ""
    yield "=== 25 largest processes ==="
    for process in largest:
        if process.pid in candidate_pids:
            status = "CANDIDATE"
        else:
            status = "PROTECTED" if protection_reason(process, survey.table, own_uid) else "SKIPPED"
        yield f"{process.footprint_kb / KB_PER_MB:8.0f} MB  {status:<9} pid {process.pid:<7} {process.comm}"
    yield ""
    yield "=== reclaimable at this moment ==="
    yield f"{total_gb(survey.candidates):.2f} GB across {len(survey.candidates)} idle renderers"
