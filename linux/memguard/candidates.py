"""Decides which processes may be reclaimed. Anything not clearly an idle renderer is protected."""
import os
from types import SimpleNamespace

from . import identity
from .processes import cpu_percent

KB_PER_MB = 1024
SAFE, RISKY = "SAFE", "RISKY"
FIREFOX_TAB_NAMES = {"Isolated Web Co", "Isolated Servic", "Web Content"}
# Firefox writes this score per process: 100-133 on screen or playing audio,
# 167 playing silent video, 200 in the background.
FIREFOX_BACKGROUND_OOM_SCORE_ADJ = 200


def renderer_risk(process):
    """SAFE for a browser tab, RISKY for an app window, None for anything else."""
    arguments = process.arguments
    if "-contentproc" in arguments:
        is_tab = process.executable in identity.FIREFOX_BROWSERS and process.comm in FIREFOX_TAB_NAMES
        return SAFE if is_tab else None
    if "--type=renderer" not in arguments or "--extension-process" in arguments:
        return None
    return SAFE if process.executable in identity.CHROMIUM_BROWSERS else RISKY


def hosts_terminal_work(process):
    if identity.is_flatpak_launch_script(process):
        return False
    return (
        identity.is_shell(process)
        or identity.is_claude(process)
        or process.comm in identity.MULTIPLEXERS_AND_REMOTES
        or process.comm in identity.TERMINAL_APPS
    )


def protection_reason(process, table, own_uid):
    """Why this process must never be ended, or None."""
    if process.uid != own_uid or own_uid == 0:
        return "not your process"
    if identity.container_engine(process):
        return "in a container"
    if any(hosts_terminal_work(member) for member in [process, *table.ancestors(process)]):
        return "under a shell, terminal, or claude session"
    if renderer_risk(process) is None:
        return "not a tab or window renderer"
    is_firefox_tab = process.oom_score_adj is not None
    if is_firefox_tab and process.oom_score_adj < FIREFOX_BACKGROUND_OOM_SCORE_ADJ:
        return "tab is on screen or playing media"
    return None


def skip_reason(process, table, cpu, own_uid, config):
    protected = protection_reason(process, table, own_uid)
    if protected:
        return protected
    if process.footprint_kb < config.CANDIDATE_MIN_MB * KB_PER_MB:
        return "too small"
    if cpu is None:
        return "idle time unknown"
    if cpu > config.CANDIDATE_IDLE_CPU_MAX:
        return "busy"
    return None


def find_candidates(earlier_table, table, config, own_uid=None):
    """Idle renderers, SAFE before RISKY, largest first. CPU use is measured between the two tables."""
    own_uid = os.getuid() if own_uid is None else own_uid
    candidates = []
    for process in table:
        if renderer_risk(process) is None:
            continue
        cpu = cpu_percent(earlier_table, table, process.pid)
        if skip_reason(process, table, cpu, own_uid, config):
            continue
        app = identity.desktop_app(process)
        candidates.append(SimpleNamespace(
            pid=process.pid, start_ticks=process.start_ticks, kb=process.footprint_kb, cpu=cpu,
            risk=renderer_risk(process), app=app[1] if app else process.executable,
            name=identity.display_name(process),
        ))
    return sorted(candidates, key=lambda candidate: (candidate.risk != SAFE, -candidate.kb))
