"""Attributes every process to the owner you would act on."""
import json
import os
from types import SimpleNamespace

from . import identity
from .jobs import was_left_by_a_terminal

DEFAULT_SESSIONS_DIR = os.path.expanduser("~/.claude/sessions")
UNKNOWN_IDLE_SECONDS = -1
SECONDS_PER_HOUR = 3600

MAIN, MCP, SHELL, SHELL_CHILD, HELPER = "main", "mcp", "shell", "shell-child", "helper"


def claude_role(process, child_of_claude):
    if not identity.is_shell(child_of_claude):
        return MCP
    return SHELL if identity.is_shell(process) else SHELL_CHILD


def attribute(process, table):
    """Returns (kind, owner_id, label, role, is_gradle)."""
    lineage = [process, *table.ancestors(process)]
    runs_under_gradle = any(identity.is_gradle(member) for member in lineage)

    if identity.is_claude(process):
        return "claude-session", process.pid, "claude", MAIN, False
    for child, ancestor in zip(lineage, lineage[1:]):
        if identity.is_claude(ancestor):
            return "claude-session", ancestor.pid, "claude", claude_role(process, child), runs_under_gradle

    if runs_under_gradle:
        return "gradle", "gradle", "Gradle and Kotlin daemons", MAIN, True

    parent = table.get(process.ppid)
    is_adopted_by_systemd = parent is None or parent.comm == "systemd"
    if is_adopted_by_systemd and identity.EDITOR_EXTENSION_DIR.search(process.command):
        return "orphan", "editor-extensions", "Orphaned editor extension servers", MAIN, False

    engine = identity.container_engine(process)
    if engine:
        return engine, engine, f"{engine.capitalize()} containers", HELPER, False

    outermost = next((m for m in reversed(lineage) if not identity.is_user_manager(m)), process)
    if was_left_by_a_terminal(outermost, table):
        return "terminal", "left-running", "Left running after a terminal closed", HELPER, False

    app = identity.desktop_app(process)
    if any(identity.is_interactive_root(member) for member in lineage):
        if identity.is_browser(process):
            kind, label = app if app and app[0] == "browser" else ("browser", process.executable)
            return kind, label, label, HELPER, False
        label = f"{app[1]} terminals" if app else "Terminals"
        return "terminal", f"terminal:{label}", label, HELPER, False

    if app:
        kind, label = app
        return kind, label, label, HELPER, False

    name = identity.display_name(process)
    return "other", name, name, MAIN, False


def attribute_all(table):
    rows = []
    for process in table:
        kind, owner_id, label, role, gradle = attribute(process, table)
        rows.append(SimpleNamespace(
            process=process, kind=kind, owner_id=owner_id, label=label, role=role, is_gradle=gradle,
        ))
    return rows


def read_sessions(sessions_dir=DEFAULT_SESSIONS_DIR):
    """Claude Code's internal session files by PID. A missing or unreadable file is skipped."""
    sessions = {}
    try:
        names = os.listdir(sessions_dir)
    except OSError:
        return sessions
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(sessions_dir, name), encoding="utf-8") as session_file:
                session = json.load(session_file)
            sessions[int(session["pid"])] = session
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sessions


def session_idle_seconds(session, now_epoch):
    status, updated_ms = session.get("status"), session.get("statusUpdatedAt")
    if status == "busy":
        return 0
    if not status or not updated_ms:
        return UNKNOWN_IDLE_SECONDS
    return max(0, int(now_epoch - updated_ms / 1000))


def owner_totals(rows, sessions, now_epoch):
    """One entry per owner, largest first."""
    owners = {}
    for row in rows:
        key = (row.kind, row.owner_id)
        owner = owners.get(key)
        if owner is None:
            owner = owners[key] = SimpleNamespace(
                kind=row.kind, owner_id=row.owner_id, label=row.label,
                kb=0, procs=0, mcp_kb=0, gradle_kb=0,
            )
        owner.kb += row.process.footprint_kb
        owner.procs += 1
        if row.role == MCP:
            owner.mcp_kb += row.process.footprint_kb
        if row.is_gradle:
            owner.gradle_kb += row.process.footprint_kb

    for owner in owners.values():
        if owner.kind == "claude-session":
            session = sessions.get(owner.owner_id, {})
            owner.label = session.get("name") or f"claude (pid {owner.owner_id})"
            owner.status = session.get("status") or "unknown"
            owner.idle_seconds = session_idle_seconds(session, now_epoch)
    return sorted(owners.values(), key=lambda owner: owner.kb, reverse=True)


def long_running_agent_children(rows, min_age_hours):
    """What claude Bash calls left running, e.g. a dev server nobody stopped."""
    return [
        row.process for row in rows
        if row.role == SHELL_CHILD and row.process.age_seconds >= min_age_hours * SECONDS_PER_HOUR
    ]
