"""One look at every process: who owns memory, what to do about it, what could be reclaimed."""
import time
from types import SimpleNamespace

from .candidates import find_candidates
from .culprits import find_culprits
from .owners import DEFAULT_SESSIONS_DIR, attribute_all, long_running_agent_children, owner_totals, read_sessions
from .processes import ProcessScanner


class Surveyor:
    def __init__(self, config, scanner=None, sessions_dir=DEFAULT_SESSIONS_DIR, own_uid=None):
        self.config = config
        self.scanner = scanner or ProcessScanner()
        self.sessions_dir = sessions_dir
        self.own_uid = own_uid
        self.previous_table = None

    def survey(self):
        """Idle CPU is measured since the previous survey, so the first one finds no candidates."""
        table = self.scanner.scan()
        rows = attribute_all(table)
        owners = owner_totals(rows, read_sessions(self.sessions_dir), time.time())
        leftovers = long_running_agent_children(rows, self.config.LONG_RUNNING_CHILD_HOURS)
        candidates = find_candidates(self.previous_table or table, table, self.config, self.own_uid)
        self.previous_table = table
        return SimpleNamespace(
            table=table, owners=owners, findings=find_culprits(owners, leftovers, self.config), candidates=candidates,
        )

    def survey_with_idle_check(self):
        self.previous_table = self.scanner.scan()
        time.sleep(self.config.IDLE_SAMPLE_SECONDS)
        return self.survey()
