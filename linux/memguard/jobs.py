"""Finds the job a process belongs to: what was started at a prompt or by a claude Bash call."""
from . import identity


def is_editor_terminal_shell(shell, parent):
    return identity.is_editor(parent) and identity.is_shell(shell) and shell.tty != 0


def starts_jobs(process):
    return (
        identity.is_claude(process)
        or identity.is_interactive_shell(process)
        or identity.is_flatpak_host(process)
        or process.comm in identity.MULTIPLEXERS_AND_REMOTES
        or process.comm in identity.TERMINAL_APPS
        or process.comm in identity.TERMINAL_PROGRAMS
    )


def was_left_by_a_terminal(process, table):
    """Adopted by systemd inside an editor's or terminal tab's scope, e.g. a dev server that outlived its shell."""
    parent = table.get(process.ppid)
    if parent is not None and not identity.is_user_manager(parent):
        return False
    if identity.is_editor(process) or "crashpad" in process.comm or identity.container_engine(process):
        return False
    unit = identity.app_unit(process.cgroup)
    if unit == identity.FLATPAK_HOST_UNIT:
        return True
    if not unit or not unit.endswith(".scope"):
        return False
    app = identity.desktop_app(process)
    return app is None or app[0] == "vscode"


def job_root(process, table):
    """The outermost program of this process's job, or None when it is not part of one.
    Wrapper shells are skipped: they end by themselves once their child does."""
    if starts_jobs(process):
        return None
    path = [process]
    started_by = None
    for ancestor in table.ancestors(process):
        if identity.is_user_manager(ancestor):
            break
        if starts_jobs(ancestor) or is_editor_terminal_shell(path[-1], ancestor):
            started_by = ancestor
            break
        path.append(ancestor)

    if started_by is None and not was_left_by_a_terminal(path[-1], table):
        return None
    runs_under_claude = any(identity.is_claude(ancestor) for ancestor in table.ancestors(process))
    if not runs_under_claude and any(identity.is_browser(member) or identity.is_editor(member) for member in path):
        return None
    return next((member for member in reversed(path) if not identity.is_shell(member)), None)
