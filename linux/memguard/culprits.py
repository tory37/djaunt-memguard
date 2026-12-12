"""Turns owner totals into plain findings. Everything here only reports."""
from types import SimpleNamespace

from .probe import KB_PER_GB

SECONDS_PER_DAY = 86400
CONTAINER_FINDING_MIN_KB = KB_PER_GB

ADVICE = {
    "gradle": "Run ./gradlew --stop in the project; it also ends a running build",
    "docker": "Stop containers you don't need: docker ps, docker stop",
    "podman": "Stop containers you don't need: podman ps, podman stop",
    "browser": "Close tabs or quit it",
    "vscode": "Close windows you don't need",
    "app": "Quit it if you don't need it",
    "terminal": "Stop what you don't need there",
    "orphan": "Safe to end: the editor restarts them when needed",
}


def gb(kb):
    return f"{kb / KB_PER_GB:.1f}"


def format_duration(seconds):
    if seconds < 0:
        return "?"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < SECONDS_PER_DAY:
        return f"{seconds // 3600}h"
    return f"{seconds // SECONDS_PER_DAY}d"


def sessions_of(owners):
    return [owner for owner in owners if owner.kind == "claude-session"]


def is_stale(session, stale_days):
    return session.idle_seconds >= stale_days * SECONDS_PER_DAY


def rolled_up(owners):
    """Folds every claude session into one row, so a dozen small ones rank as the one cost they are."""
    sessions = sessions_of(owners)
    rows = [owner for owner in owners if owner.kind != "claude-session"]
    if sessions:
        rows.append(SimpleNamespace(
            kind="claude-session", label=f"Claude sessions ({len(sessions)})",
            kb=sum(session.kb for session in sessions),
            procs=sum(session.procs for session in sessions),
        ))
    return sorted(rows, key=lambda owner: owner.kb, reverse=True)


def session_findings(sessions, stale_days):
    if not sessions:
        return
    yield (
        f"{len(sessions)} claude sessions use {gb(sum(s.kb for s in sessions))} GB, "
        f"{gb(sum(s.mcp_kb for s in sessions))} GB of it MCP servers"
    )
    stale = [session for session in sessions if is_stale(session, stale_days)]
    if stale:
        yield (
            f"{len(stale)} sessions idle {stale_days}+ days hold {gb(sum(s.kb for s in stale))} GB. "
            "/exit them; claude --resume brings them back"
        )


def gradle_finding(owners):
    total_kb = sum(owner.gradle_kb for owner in owners)
    if not total_kb:
        return
    in_sessions = [session.label for session in sessions_of(owners) if session.gradle_kb]
    started_by = f", some under claude session {', '.join(in_sessions)}" if in_sessions else ""
    yield f"Gradle and Kotlin daemons hold {gb(total_kb)} GB{started_by}. {ADVICE['gradle']}"


def find_culprits(owners, leftovers, config):
    findings = [*session_findings(sessions_of(owners), config.STALE_SESSION_DAYS), *gradle_finding(owners)]
    for owner in owners:
        if owner.kind == "orphan":
            findings.append(
                f"Orphaned editor extension servers hold {gb(owner.kb)} GB ({owner.procs} procs). "
                "The editor restarts them when needed"
            )
        if owner.kind in ("docker", "podman") and owner.kb >= CONTAINER_FINDING_MIN_KB:
            findings.append(f"{owner.label} hold {gb(owner.kb)} GB. {ADVICE[owner.kind]}")
    if leftovers:
        findings.append(
            f"Claude Bash commands still running after {config.LONG_RUNNING_CHILD_HOURS}h: {len(leftovers)}, "
            f"holding {gb(sum(process.footprint_kb for process in leftovers))} GB "
            f"(pid {' '.join(str(process.pid) for process in leftovers)})"
        )
    return findings


def biggest_owner_message(owners):
    """Names what to act on first, for an alert."""
    if not owners:
        return ""
    biggest = rolled_up(owners)[0]
    message = f"Biggest: {biggest.label}, {gb(biggest.kb)} GB."
    if biggest.kind != "claude-session":
        advice = ADVICE.get(biggest.kind)
        return f"{message} {advice}." if advice else message

    largest = max(sessions_of(owners), key=lambda session: session.kb)
    message += f" Largest is \"{largest.label}\", {gb(largest.kb)} GB"
    if largest.gradle_kb > largest.kb / 2:
        return f"{message}, mostly Gradle. {ADVICE['gradle']}."
    return f"{message}. /exit it; claude --resume brings it back."
