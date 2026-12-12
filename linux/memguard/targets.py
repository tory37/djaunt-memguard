"""Groups processes into things you would stop as one: Gradle, a dev job, idle tabs, an app."""
from types import SimpleNamespace

from . import identity
from .candidates import KB_PER_MB
from .jobs import job_root
from .processes import cpu_percent
from .reclaim import choose_until

GRADLE, JOB, TABS, APP, EDITOR = "gradle", "job", "tabs", "app", "editor"
INTERPRETERS = ("node", "python", "ruby", "bun", "deno", "perl", "php")
EDITOR_SERVER_MARKER = "/resources/app/extensions/"
# Matched against the app ID. These hold unsaved work, so they go last.
UNSAVED_WORK_APPS = (
    "jetbrains", "idea", "pycharm", "webstorm", "goland", "android-studio", "zed", "sublime", "texteditor",
    "builder", "emacs", "gvim", "libreoffice", "obsidian", "gimp", "inkscape", "blender", "krita",
)

NEXT_STEPS = {
    GRADLE: "Run your build again when ready.",
    JOB: "Start it again when ready. If it keeps growing, it may be leaking.",
    TABS: "They reload when you open them or press reload.",
    APP: "Open it again when ready. Unsaved work in it may be lost.",
    EDITOR: "The editor restarts its language servers, or asks you to.",
}


def program_name(process):
    """A name you would recognize: the script for an interpreter, else the program."""
    name = identity.display_name(process).split(" (")[0]
    if not name.startswith(INTERPRETERS):
        return name
    script = next((argument for argument in process.arguments[1:] if not argument.startswith("-")), None)
    return f"{name} {script.rpartition('/')[2]}" if script else name


def make_target(kind, label, processes, root_pid=None):
    """Apps get SIGTERM on their main process only, so they can save and close their children themselves."""
    pids = {process.pid for process in processes}
    if kind == APP:
        first_wave = [process for process in processes if process.ppid not in pids]
    else:
        first_wave = processes
    return SimpleNamespace(
        kind=kind, label=label, processes=processes, first_wave=first_wave, root_pid=root_pid,
        kb=sum(process.footprint_kb for process in processes), build_running=False,
    )


def descendants(root, table):
    return [process for process in table if any(ancestor is root for ancestor in table.ancestors(process))]


def is_build_running(gradle_processes, table, earlier_table, config):
    if any(identity.is_gradle_client(process) for process in table):
        return True
    usages = (cpu_percent(earlier_table, table, process.pid) for process in gradle_processes)
    return any(usage is not None and usage > config.GRADLE_BUSY_CPU for usage in usages)


def largest_first(targets):
    return sorted(targets, key=lambda target: target.kb, reverse=True)


class StopChoices:
    def __init__(self, table, earlier_table, rows, candidates, rules, config):
        self.table = table
        self.rules = rules
        self.config = config
        self.gradle = self._gradle_target(rows, earlier_table)
        self.jobs = self._job_targets(rows)
        self.safe_candidates = [
            candidate for candidate in candidates
            if candidate.risk == "SAFE" and rules.admits(table.get(candidate.pid))
        ]
        self.apps = self._app_targets(rows)

    def _gradle_target(self, rows, earlier_table):
        processes = [row.process for row in rows if row.is_gradle and self.rules.allows(row.process)]
        if not processes:
            return None
        target = make_target(GRADLE, "Gradle", processes)
        target.build_running = is_build_running(processes, self.table, earlier_table, self.config)
        return target

    def _job_targets(self, rows):
        members_by_root = {}
        for row in rows:
            if row.is_gradle or not self.rules.allows(row.process):
                continue
            root = job_root(row.process, self.table)
            if root:
                members_by_root.setdefault(root.pid, []).append(row.process)
        targets = []
        for root_pid, members in members_by_root.items():
            largest = max(members, key=lambda process: process.footprint_kb)
            targets.append(make_target(JOB, program_name(largest), members, root_pid))
        return largest_first(targets)

    def _app_targets(self, rows):
        members_by_app = {}
        for row in rows:
            unit = identity.app_unit(row.process.cgroup) or ""
            if row.kind in ("app", "browser", "vscode") and unit.startswith("app-"):
                members_by_app.setdefault((row.kind, row.label), []).append(row.process)

        targets = []
        for (kind, label), members in members_by_app.items():
            hosts_terminals = any(
                process.pid in self.rules.terminal_hosts or process.comm in identity.TERMINAL_APPS
                for process in members
            )
            stoppable = [process for process in members if self.rules.allows(process)]
            if hosts_terminals and kind == "vscode":
                servers = [process for process in stoppable if self._is_editor_server(process)]
                if servers:
                    targets.append(make_target(EDITOR, f"{label} language servers", servers))
            elif stoppable and not hosts_terminals:
                target = make_target(APP, label, stoppable)
                target.holds_unsaved_work = kind == "vscode" or self._holds_unsaved_work(stoppable[0])
                targets.append(target)
        targets = largest_first(targets)
        return sorted(targets, key=lambda target: target.kind == EDITOR or target.holds_unsaved_work)

    @staticmethod
    def _is_editor_server(process):
        return EDITOR_SERVER_MARKER in process.command or bool(identity.EDITOR_EXTENSION_DIR.search(process.command))

    @staticmethod
    def _holds_unsaved_work(process):
        app_id = (identity.app_id_from_unit(identity.app_unit(process.cgroup)) or "").lower()
        return any(name in app_id for name in UNSAVED_WORK_APPS)

    def tabs(self, target_gb):
        """Enough idle tabs to reach the target, as one thing to stop."""
        chosen = choose_until(self.safe_candidates, target_gb)
        if not chosen:
            return None
        apps = {candidate.app for candidate in chosen}
        owner = f"{apps.pop()} " if len(apps) == 1 else "browser "
        noun = "tab" if len(chosen) == 1 else "tabs"
        processes = [self.table.get(candidate.pid) for candidate in chosen]
        return make_target(TABS, f"{len(chosen)} idle {owner}{noun}", processes)

    def restartable(self):
        """Gradle and dev jobs, largest first."""
        return largest_first([*([self.gradle] if self.gradle else []), *self.jobs])

    def worth_offering(self):
        """The biggest restartable thing that is large enough for a button, or None."""
        biggest = next(iter(self.restartable()), None)
        return biggest if biggest and biggest.kb >= self.config.OFFER_MIN_MB * KB_PER_MB else None

    def emergency_ranking(self, tabs_target_gb):
        """What the last-resort stop would end, in order. Apps count only when nothing restartable is large enough."""
        minimum_kb = self.config.EMERGENCY_MIN_VICTIM_MB * KB_PER_MB
        tabs = self.tabs(tabs_target_gb)
        restartable = [*self.restartable(), *([tabs] if tabs else [])]
        large_enough = largest_first([target for target in restartable if target.kb >= minimum_kb])
        return large_enough or [target for target in self.apps if target.kb >= minimum_kb]

    def for_pid(self, pid):
        """One process and what it started, minus anything on the never-list."""
        process = self.table.get(pid)
        members = [member for member in [process, *descendants(process, self.table)] if self.rules.allows(member)]
        is_app = identity.is_browser(process) or (identity.desktop_app(process) and not job_root(process, self.table))
        return make_target(APP if is_app else JOB, program_name(process), members, pid)
