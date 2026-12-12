"""What each alert says and which buttons it carries. Pure text, no delivery."""
import os
import time
from types import SimpleNamespace

from .culprits import biggest_owner_message, gb
from .targets import GRADLE, JOB, NEXT_STEPS
from .tier import CRITICAL, OK

STOP, FREE_TABS, SHOW_REPORT = "stop", "tabs", "report"


def sentence(text):
    return f"{text[0].upper()}{text[1:]}."


def identities(processes):
    """PID and start time of each process, so a later click can refuse anything else."""
    return ",".join(f"{process.pid}:{process.start_ticks}" for process in processes)


def stop_label(target):
    running = ", build running" if target.build_running else ""
    return f"Stop {target.label} ({gb(target.kb)} GB{running})"


def choices(survey, tabs_target_gb):
    """At most three buttons: (name, label, CLI arguments the click runs)."""
    buttons = []
    target = survey.choices.worth_offering()
    if target:
        arguments = ["stop", *(["gradle"] if target.kind == GRADLE else []), "--only", identities(target.processes)]
        if target.kind == GRADLE and not target.build_running:
            arguments.append("--unless-building")
        buttons.append((STOP, stop_label(target), arguments))
    tabs = survey.choices.tabs(tabs_target_gb)
    if tabs:
        buttons.append((FREE_TABS, f"Free idle tabs ({gb(tabs.kb)} GB)", ["reclaim", "--safe"]))
    buttons.append((SHOW_REPORT, "Show everything", ["report", "--open"]))
    return buttons


def tier_alert(tier, reason, survey, tabs_target_gb):
    if tier == OK:
        return SimpleNamespace(title="Memory recovered", body=f"Back to healthy: {reason}.", urgency="low", buttons=[])
    is_critical = tier == CRITICAL
    return SimpleNamespace(
        title="Memory critical: act now" if is_critical else "Memory getting tight",
        body=f"{sentence(reason)} {biggest_owner_message(survey.owners)}",
        urgency="critical" if is_critical else "normal",
        buttons=choices(survey, tabs_target_gb),
    )


def emergency_alert(finished, when=None):
    """Says what the last-resort stop did, why, and what to do next."""
    target = finished.target
    before, after = finished.sample_before, finished.sample_after
    clock = time.strftime("%H:%M", time.localtime(when))
    where = f" in {os.path.basename(finished.directory)}" if target.kind == JOB and finished.directory else ""
    what = f"{target.label}{where}"
    if finished.has_exited:
        title = f"Stopped {what} so your machine wouldn't lock up"
        opening = f"MemGuard did this at {clock}"
    else:
        title = f"Tried to stop {what}: your machine is about to lock up"
        opening = f"MemGuard told it to end at {clock}, but it has not exited"
    body = (
        f"{opening}: {finished.reason}. It held {gb(target.kb)} GB. Available memory went from "
        f"{before.available_gb:.1f} to {after.available_gb:.1f} GB ({after.available_pct:.0f}%)."
    )
    if target.build_running:
        body += " A build was running."
    summary = f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(when))}, {what} ({gb(target.kb)} GB): {finished.reason}"
    return SimpleNamespace(
        title=title, body=f"{body} {NEXT_STEPS[target.kind]}", urgency="critical", buttons=[], summary=summary,
    )


def names_of(kills):
    names = list(dict.fromkeys(kill.name for kill in kills))
    if len(names) > 2:
        return f"{', '.join(names[:2])} and {len(names) - 2} more"
    return " and ".join(names)


def kernel_kill_alert(kills):
    """For kills of one kind: all machine-wide, or all in the same limited group."""
    details = ", ".join(f"{kill.name} (pid {kill.pid}, {gb(kill.kb)} GB)" for kill in kills[:3])
    limited_to = kills[0].limited_to
    if limited_to:
        return SimpleNamespace(
            title=f"Linux killed {names_of(kills)} in {limited_to}",
            body=f"It hit its own memory limit; your machine did not run out. MemGuard did not do this. Ended: {details}. "
                 "Raise that limit, or look for a leak there.",
            urgency="normal", buttons=[],
        )
    return SimpleNamespace(
        title=f"Linux killed {names_of(kills)} because memory ran out",
        body=f"The whole machine ran out of memory, so the kernel chose what to end. MemGuard did not do this. "
             f"Ended: {details}. Start it again when ready. Unsaved work in it is lost.",
        urgency="critical", buttons=[],
    )


def unexplained_kernel_kill_alert(count):
    noun = "a process" if count == 1 else f"{count} processes"
    return SimpleNamespace(
        title=f"Linux killed {noun} because memory ran out",
        body="MemGuard did not do this, and it could not read the kernel log to see which. "
             "Run: journalctl -k --grep 'Killed process'",
        urgency="critical", buttons=[],
    )
