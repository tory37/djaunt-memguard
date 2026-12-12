"""The djt-memguard command line on Linux."""
import json
import os
import subprocess
import sys
import time

from . import service
from .candidates import KB_PER_MB, protection_reason
from .config import load_config
from .culprits import format_duration, gb, is_stale, rolled_up, sessions_of
from .probe import read_sample
from .reclaim import Refused, choose_until, terminate, total_gb
from .relief import run_relief
from .state import StateDir, build_state, target_for
from .survey import Surveyor
from .tier import TIER_NAMES, evaluate_raw_tier

HELP = """\
djt-memguard <command>

  status             current tier and all metrics (default)
  top                what is reclaimable, and what is protected
  culprits           memory by owner (claude sessions, Gradle, containers, apps) and what to do
  relief             compress idle background apps into swap; ends nothing
  reclaim <pid>      terminate one idle renderer, re-checked against protection
  reclaim --safe [--dry-run] [gb]
                     reclaim SAFE candidates until roughly [gb] is freed; the
                     default lifts available memory back over warn (at least 1 GB)
  pause [minutes]    silence relief and alerts (default 60)
  resume             cancel a pause
  log [lines]        recent activity
  json               print the current state
  install            install and start the user service, link the CLI
  uninstall          stop and remove the user service and the link
  install-thrash-guard
                     opt-in, uses sudo: the kernel OOM-kills a process instead of freezing
  uninstall-thrash-guard
                     undo install-thrash-guard
"""

TIER_COLORS = {"OK": "32", "WARN": "33", "CRITICAL": "31"}
BOLD = "1"
PROTECTED_SAMPLE_MIN_MB = 50
PROTECTED_SAMPLE_SIZE = 12


def styled(text, code):
    return f"\033[{code}m{text}\033[0m" if sys.stdout.isatty() else text


def show(name, value):
    print(f"  {name:<22} {value}")


def or_unavailable(value, template):
    return "not available" if value is None else template.format(value)


class Cli:
    def __init__(self):
        self.state_dir = StateDir()
        self.config = load_config(self.state_dir.path)
        self.surveyor = Surveyor(self.config)

    def read_tier(self):
        """(sample, settled tier, raw tier, reason, daemon state). Reads the daemon's tier and never advances it."""
        sample = read_sample()
        published = self.state_dir.read_published()
        if published:
            sample.swap_growth_gb_per_min = published["swap_growth_gb_per_min"]
        raw_tier, reason = evaluate_raw_tier(sample, self.config)
        tier = published["tier"] if published else raw_tier
        return sample, tier, raw_tier, reason, published

    def status(self):
        config = self.config
        sample, tier, raw_tier, reason, published = self.read_tier()
        survey = self.surveyor.survey_with_idle_check()
        tier_name = TIER_NAMES[tier]
        print(f"{styled(f'Djaunt MemGuard: {tier_name}', TIER_COLORS[tier_name])}  ({reason})")
        if raw_tier != tier:
            print(f"  (reading {TIER_NAMES[raw_tier]}, holding until it repeats)")
        if not published:
            print("  (daemon not running: this is a single reading, and nothing will alert you)")
        print()
        show("memory available", f"{sample.available_pct:.1f}%, {sample.available_gb:.1f} of {sample.mem_total_gb:.1f} GB "
                                 f"(warn {config.WARN_AVAILABLE_PCT}%, critical {config.CRIT_AVAILABLE_PCT}%)")
        show("memory stalls", or_unavailable(sample.psi_some_avg10, "some {:.1f}%")
             + or_unavailable(sample.psi_full_avg10, ", full {:.1f}% of the last 10 s"))
        if sample.swap_total_gb:
            show("swap", f"{sample.swap_used_gb:.1f} GB used, {sample.swap_free_gb:.1f} GB free")
            show("swap growth", f"{sample.swap_growth_gb_per_min:.1f} GB/min" if published else "needs the daemon")
        else:
            show("swap", "none")
        show("zram cost", or_unavailable(sample.zram_ram_gb, "{:.2f} GB of RAM holds the compressed swap"))
        show("reclaimable", f"{total_gb(survey.candidates):.1f} GB from idle renderers")
        show("thrash guard", self.describe_thrash_guard())
        paused_until = self.state_dir.paused_until()
        if paused_until:
            print(f"\n  paused until {time.strftime('%H:%M', time.localtime(paused_until))}")
        print()

    @staticmethod
    def describe_thrash_guard():
        min_ttl_ms = service.thrash_guard_ms()
        if min_ttl_ms is None:
            return "not available on this kernel"
        if min_ttl_ms == 0:
            return "off (djt-memguard install-thrash-guard)"
        return f"on, {min_ttl_ms} ms: the kernel OOM-kills instead of freezing"

    def json(self):
        sample, tier, _, reason, _ = self.read_tier()
        survey = self.surveyor.survey_with_idle_check()
        paused = self.state_dir.paused_until() is not None
        print(json.dumps(build_state(sample, tier, reason, survey, paused, self.config), indent=2))

    def top(self):
        survey = self.surveyor.survey_with_idle_check()
        print(styled("Reclaimable (idle browser tabs and app windows)", BOLD))
        for candidate in survey.candidates:
            print(f"  {candidate.risk:<6} {candidate.kb / KB_PER_MB:7.0f} MB  pid {candidate.pid:<7} "
                  f"{candidate.app} ({candidate.name})")
        if not survey.candidates:
            print("  none")
        print(f"\n{styled('Protected sample (agents, shells, builds, containers, and their subtrees)', BOLD)}")
        protected = [
            process for process in survey.table
            if process.footprint_kb >= PROTECTED_SAMPLE_MIN_MB * KB_PER_MB
            and protection_reason(process, survey.table, os.getuid())
        ]
        protected.sort(key=lambda process: process.footprint_kb, reverse=True)
        for process in protected[:PROTECTED_SAMPLE_SIZE]:
            reason = protection_reason(process, survey.table, os.getuid())
            print(f"  {process.footprint_kb / KB_PER_MB:7.0f} MB  pid {process.pid:<7} {process.comm:<16} {reason}")
        print(f"\n  total reclaimable: {total_gb(survey.candidates):.2f} GB\n")

    def culprits(self):
        survey = self.surveyor.survey()
        stale_days = self.config.STALE_SESSION_DAYS
        print(styled("Where memory is going", BOLD))
        for owner in rolled_up(survey.owners)[:10]:
            print(f"  {gb(owner.kb):>6} GB  {owner.kind:<16} {owner.label} ({owner.procs} procs)")
        print(f"\n{styled('Claude sessions', BOLD)}  (name, idle, GB; * = idle {stale_days}+ days)")
        for session in sessions_of(survey.owners):
            marker = "*" if is_stale(session, stale_days) else " "
            print(f"  {marker} {session.label[:40]:<40} {format_duration(session.idle_seconds):>5} idle  "
                  f"{gb(session.kb):>5} GB  pid {session.owner_id}")
        if survey.findings:
            print(f"\n{styled('Findings', BOLD)}")
            for finding in survey.findings:
                print(f"  - {finding}")
        print()

    def relief(self):
        print(run_relief(self.config, self.state_dir.log))

    def reclaim(self, arguments):
        if not arguments:
            sys.exit("usage: djt-memguard reclaim <pid> | --safe [--dry-run] [gb]")
        if arguments[0] == "--safe":
            self.reclaim_safe(arguments[1:])
        else:
            self.reclaim_pid(parse_number_argument(arguments[0], int))

    def reclaim_pid(self, pid):
        survey = self.surveyor.survey_with_idle_check()
        candidate = next((candidate for candidate in survey.candidates if candidate.pid == pid), None)
        if candidate is None:
            process = survey.table.get(pid)
            if process is None:
                sys.exit(f"pid {pid} no longer exists")
            reason = protection_reason(process, survey.table, os.getuid()) or "busy or too small"
            self.state_dir.log(f"REFUSED reclaim of pid {pid}: {reason}")
            sys.exit(f"refusing: pid {pid}: {reason}")
        if not self.terminate_and_log(candidate, survey.table):
            sys.exit(1)
        print(f"reclaimed about {candidate.kb // KB_PER_MB} MB")

    def reclaim_safe(self, arguments):
        dry_run = "--dry-run" in arguments
        amounts = [argument for argument in arguments if argument != "--dry-run"]
        survey = self.surveyor.survey_with_idle_check()
        if amounts:
            target_gb = parse_number_argument(amounts[0], float)
        else:
            sample = read_sample()
            target_gb = target_for(sample, survey, self.config)
            goal_pct = self.config.WARN_AVAILABLE_PCT + self.config.RECLAIM_MARGIN_PCT
            print(f"{sample.available_pct:.1f}% available: target {target_gb:.1f} GB "
                  f"(goal {goal_pct}% available, at least {self.config.RECLAIM_FLOOR_GB} GB, limited to what idle tabs hold)")
        chosen = choose_until(survey.candidates, target_gb)
        if dry_run:
            for candidate in chosen:
                print(f"would reclaim pid {candidate.pid} ({candidate.kb // KB_PER_MB} MB) {candidate.app}")
            print(f"would free about {total_gb(chosen):.2f} GB (dry run, nothing signalled)")
            return
        ended = [candidate for candidate in chosen if self.terminate_and_log(candidate, survey.table)]
        print(f"freed about {total_gb(ended):.2f} GB by ending {len(ended)} idle tab processes")

    def terminate_and_log(self, candidate, listing_table):
        try:
            terminate(candidate, listing_table, self.surveyor.scanner, self.config)
        except (Refused, OSError) as error:
            self.state_dir.log(f"REFUSED reclaim: {error}")
            print(f"refusing: {error}", file=sys.stderr)
            return False
        self.state_dir.log(f"reclaimed pid {candidate.pid} ({candidate.kb // KB_PER_MB} MB) {candidate.app}")
        return True

    def pause(self, arguments):
        minutes = parse_number_argument(arguments[0], int) if arguments else 60
        self.state_dir.pause(minutes)
        print(f"paused for {minutes} minutes")

    def resume(self):
        self.state_dir.resume()
        print("resumed")

    def log(self, arguments):
        line_count = parse_number_argument(arguments[0], int) if arguments else 40
        if not os.path.exists(self.state_dir.log_file):
            print("no activity yet")
            return
        with open(self.state_dir.log_file, encoding="utf-8") as log_file:
            print("".join(log_file.readlines()[-line_count:]), end="")


def parse_number_argument(text, number_type):
    try:
        number = number_type(text)
    except ValueError:
        number = -1
    if not 0 < number < float("inf"):
        sys.exit(f"not a valid number: {text}")
    return number


def main(arguments):
    command, *rest = arguments or ["status"]
    service_commands = {
        "install": service.install,
        "uninstall": service.uninstall,
        "install-thrash-guard": service.install_thrash_guard,
        "uninstall-thrash-guard": service.uninstall_thrash_guard,
    }
    if command in ("help", "-h", "--help"):
        print(HELP, end="")
    elif command in service_commands:
        try:
            service_commands[command]()
        except subprocess.CalledProcessError as error:
            sys.exit(f"{' '.join(error.cmd)} failed")
    elif command in ("status", "json", "top", "culprits", "relief", "resume"):
        getattr(Cli(), command)()
    elif command in ("reclaim", "pause", "log"):
        getattr(Cli(), command)(rest)
    else:
        sys.exit(f"unknown command: {command} (try 'djt-memguard help')")
