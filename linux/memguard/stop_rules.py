"""The never-list: what must not be ended, by the last-resort stop or by a stop command."""
import os

from . import identity
from .jobs import is_editor_terminal_shell

# Session services are already covered by their cgroup. The names cover desktops that do not use slices.
DESKTOP_COMMANDS = {
    "gnome-shell", "Xwayland", "Xorg", "mutter", "mutter-x11-fram", "kwin_wayland", "kwin_x11", "plasmashell",
    "sway", "Hyprland", "gnome-session-b", "gnome-session-c", "gnome-session-i", "gnome-keyring-d",
    "pipewire", "pipewire-pulse", "wireplumber", "pulseaudio",
    "dbus-broker", "dbus-broker-lau", "dbus-daemon", "xdg-dbus-proxy", "at-spi-bus-laun", "at-spi2-registr",
    "xdg-desktop-por", "xdg-document-po", "xdg-permission-", "flatpak-portal", "ibus-daemon",
    "ssh-agent", "gpg-agent",
}


def admit_any(_process):
    return True


class StopRules:
    def __init__(self, table, own_uid=None, admits=admit_any):
        self.own_uid = os.getuid() if own_uid is None else own_uid
        self.admits = admits
        self.terminal_hosts = self._find_terminal_hosts(table)

    @staticmethod
    def _find_terminal_hosts(table):
        """Every ancestor of a terminal or claude session, such as the editor's pty host."""
        hosts = set()
        for process in table:
            parent = table.get(process.ppid)
            is_terminal_session = (
                identity.is_claude(process)
                or identity.is_interactive_shell(process)
                or (parent is not None and is_editor_terminal_shell(process, parent))
            )
            if is_terminal_session:
                hosts.update(ancestor.pid for ancestor in table.ancestors(process))
        return hosts

    def never_reason(self, process):
        """Why this process must not be ended, or None."""
        if process.uid != self.own_uid or self.own_uid == 0:
            return "not your process"
        if process.pid in (1, os.getpid()) or "djt-memguard" in process.command:
            return "memguard itself"
        if identity.container_engine(process):
            return "in a container"
        if identity.is_user_manager(process) or process.comm in DESKTOP_COMMANDS:
            return "part of the desktop"
        if "/session.slice/" in process.cgroup or "/user.slice/" not in process.cgroup:
            return "part of the desktop or a system service"
        if identity.is_claude(process):
            return "a claude session"
        if identity.is_shell(process):
            return "a shell"
        if process.comm in identity.TERMINAL_APPS or process.comm in identity.MULTIPLEXERS_AND_REMOTES:
            return "a terminal"
        if process.comm in identity.TERMINAL_PROGRAMS:
            return "may hold unsaved work or a login"
        if process.pid in self.terminal_hosts or identity.is_flatpak_host(process):
            return "ending it would take terminals or claude sessions with it"
        unit = identity.app_unit(process.cgroup) or ""
        is_background_service = unit.endswith(".service") and not unit.startswith("app-")
        if is_background_service and unit != identity.FLATPAK_HOST_UNIT:
            return f"a background service; use systemctl --user stop {unit}"
        if not self.admits(process):
            return "outside the allowed set"
        return None

    def allows(self, process):
        return self.never_reason(process) is None
