"""One look at every process: who owns memory, what to do about it, what could be reclaimed."""
import os
import time
from types import SimpleNamespace

from .candidates import find_candidates
from .culprits import find_culprits
from .owners import DEFAULT_SESSIONS_DIR, attribute_all, long_running_agent_children, owner_totals, read_sessions
from .processes import ProcessScanner
from .reclaim import reclaim_target_gb, safe_only, total_gb
from .stop_rules import StopRules, admit_any
from .targets import StopChoices


class Surveyor:
    def __init__(self, config, scanner=None, sessions_dir=DEFAULT_SESSIONS_DIR, own_uid=None, admits=admit_any):
        self.config = config
        self.scanner = scanner or ProcessScanner()
        self.sessions_dir = sessions_dir
        self.own_uid = os.getuid() if own_uid is None else own_uid
        self.admits = admits
        self.previous_table = None

    def look(self):
        """Who holds memory and what could be stopped, from /proc alone: no file that may have to come from disk.
        Idle CPU is measured since the previous look, so the first one finds no idle tabs."""
        table = self.scanner.scan()
        earlier_table = self.previous_table or table
        rows = attribute_all(table)
        candidates = find_candidates(earlier_table, table, self.config, self.own_uid)
        rules = StopRules(table, self.own_uid, self.admits)
        self.previous_table = table
        return SimpleNamespace(
            table=table, rows=rows, candidates=candidates, rules=rules,
            choices=StopChoices(table, earlier_table, rows, candidates, rules, self.config),
        )

    def look_for_emergency(self, sample):
        view = self.look()
        ranking = self.emergency_ranking(view, sample)
        view.emergency_target = ranking[0] if ranking else None
        return view

    def emergency_ranking(self, view, sample):
        safe_gb = total_gb(safe_only(view.candidates))
        target_gb = reclaim_target_gb(sample.available_pct, sample.mem_total_gb, safe_gb, self.config)
        return view.choices.emergency_ranking(target_gb)

    def complete(self, view):
        """Adds owners and findings, which need the claude session files."""
        view.owners = owner_totals(view.rows, read_sessions(self.sessions_dir), time.time())
        leftovers = long_running_agent_children(view.rows, self.config.LONG_RUNNING_CHILD_HOURS)
        view.findings = find_culprits(view.owners, leftovers, self.config)
        return view

    def survey(self):
        return self.complete(self.look())

    def survey_with_idle_check(self):
        self.previous_table = self.scanner.scan()
        time.sleep(self.config.IDLE_SAMPLE_SECONDS)
        return self.survey()
