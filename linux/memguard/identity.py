"""Recognizes what a process is: a shell, a claude session, a container, an app."""
import re

SHELLS = {"zsh", "bash", "sh", "dash", "fish", "csh", "tcsh", "ksh", "login", "nu"}
MULTIPLEXERS_AND_REMOTES = {"tmux", "tmux: server", "screen", "zellij", "sshd", "sshd-session", "mosh-server"}
# The kernel cuts names to 15 characters.
TERMINAL_APPS = {
    "gnome-terminal-", "ptyxis", "ptyxis-agent", "kgx", "konsole", "kitty", "alacritty",
    "ghostty", "wezterm-gui", "foot", "tilix", "xterm", "xfce4-terminal", "terminator",
}
CHROMIUM_BROWSERS = {
    "chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave",
    "brave-browser", "msedge", "microsoft-edge", "microsoft-edge-stable", "vivaldi", "vivaldi-bin", "opera",
}
FIREFOX_BROWSERS = {"firefox", "firefox-bin", "firefox-esr", "librewolf", "waterfox", "floorp", "zen", "zen-bin"}

EDITORS = {"code", "code-insiders", "codium", "cursor"}
# Run inside a terminal, but hold unsaved work, a login, or an agent's session.
TERMINAL_PROGRAMS = {
    "vim", "nvim", "vi", "emacs", "nano", "hx", "micro", "ssh", "mosh-client", "sudo", "su", "less", "man",
    "codex", "gemini", "opencode", "aider",
}
SHELL_OPTIONS_WITH_VALUE = {"--init-file", "--rcfile", "-o", "+o", "-O", "+O"}

GRADLE_CLIENT_MARKERS = ("org.gradle.wrapper.GradleWrapperMain", "org.gradle.launcher.GradleMain")
GRADLE_MARKERS = (
    "org.gradle.launcher.daemon", "GradleDaemon", "KotlinCompileDaemon",
    "GradleWorkerMain", "worker.org.gradle.process",
)
EDITOR_EXTENSION_DIR = re.compile(r"/\.(vscode|vscode-insiders|vscode-server|cursor|cursor-server)/extensions/")

DOCKER_CGROUP = re.compile(r"/docker-[0-9a-f]+\.scope|/docker/[0-9a-f]{12,}|/(docker|containerd)\.service")
PODMAN_CGROUP = re.compile(r"/libpod-|/podman\.service")
DOCKER_COMMANDS = {"dockerd", "containerd", "containerd-shim", "docker-proxy"}
PODMAN_COMMANDS = {"conmon"}
# Runs what a Flatpak app starts on the host, such as an editor's terminals.
FLATPAK_HOST_UNIT = "flatpak-session-helper.service"
FLATPAK_HOST_COMMAND = "flatpak-session"

SYSTEMD_ESCAPE = re.compile(r"\\x([0-9a-f]{2})")
DBUS_ACTIVATED_UNIT = re.compile(r"^dbus-:[\d.]+-(.+)$")
EDITOR_LABELS = {
    "com.microsoft.VSCode": "VS Code", "com.visualstudio.code": "VS Code", "code": "VS Code",
    "code-insiders": "VS Code Insiders", "com.visualstudio.code.insiders": "VS Code Insiders",
    "cursor": "Cursor", "com.cursor.Cursor": "Cursor",
}
BROWSER_LABELS = {
    "org.mozilla.firefox": "Firefox", "firefox": "Firefox",
    "google-chrome": "Chrome", "com.google.Chrome": "Chrome",
    "chromium-browser": "Chromium", "org.chromium.Chromium": "Chromium",
    "brave-browser": "Brave", "com.brave.Browser": "Brave",
    "microsoft-edge": "Edge", "com.microsoft.Edge": "Edge",
    "vivaldi-stable": "Vivaldi", "com.vivaldi.Vivaldi": "Vivaldi",
    "io.gitlab.librewolf-community": "LibreWolf", "app.zen_browser.zen": "Zen",
}


def is_shell(process):
    return process.comm in SHELLS or process.executable.lstrip("-") in SHELLS


def is_claude(process):
    # Some sessions run the versioned binary directly, which is then named after its version.
    is_versioned_binary = "/claude/versions/" in process.command.split("\0", 1)[0]
    return process.comm == "claude" or process.executable == "claude" or is_versioned_binary


def is_gradle(process):
    return process.executable.startswith("java") and any(marker in process.command for marker in GRADLE_MARKERS)


def is_gradle_client(process):
    """The short-lived process that waits while a build runs."""
    return process.executable.startswith("java") and any(
        marker in process.command for marker in GRADLE_CLIENT_MARKERS
    )


def is_interactive_shell(process):
    """A shell someone types into, not one running a script or a -c command."""
    if not is_shell(process):
        return False
    skip_value = False
    for argument in process.arguments[1:]:
        if skip_value:
            skip_value = False
        elif argument in SHELL_OPTIONS_WITH_VALUE:
            skip_value = True
        elif argument.startswith("--"):
            continue
        elif not argument.startswith(("-", "+")) or "c" in argument:
            return False
    return True


def is_editor(process):
    return process.executable in EDITORS


def is_user_manager(process):
    return process.comm in ("systemd", "(sd-pam)")


def is_flatpak_launch_script(process):
    """Flatpak apps often start from a shell script that stays as their parent."""
    arguments = process.arguments
    return (
        is_shell(process)
        and process.tty == 0
        and "/app-flatpak-" in process.cgroup
        and len(arguments) > 1
        and arguments[1].startswith("/app/")
    )


def is_interactive_root(process):
    """A shell on a terminal, or a program that hosts remote or detached shells."""
    return (is_shell(process) and process.tty != 0) or process.comm in MULTIPLEXERS_AND_REMOTES


def is_flatpak_host(process):
    return process.comm == FLATPAK_HOST_COMMAND


def is_browser(process):
    return process.executable in CHROMIUM_BROWSERS or process.executable in FIREFOX_BROWSERS


def container_engine(process):
    if process.comm in PODMAN_COMMANDS or PODMAN_CGROUP.search(process.cgroup):
        return "podman"
    if process.comm in DOCKER_COMMANDS or DOCKER_CGROUP.search(process.cgroup):
        return "docker"
    return None


def decode_systemd_escapes(text):
    return SYSTEMD_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), text)


def app_unit(cgroup):
    """The unit directly under app.slice, e.g. app-gnome-org.mozilla.firefox-15841.scope."""
    _, found, path = cgroup.partition("/app.slice/")
    if not found:
        return None
    return next((part for part in path.split("/") if not part.endswith(".slice")), None)


def app_id_from_unit(unit):
    """Application ID in a systemd unit name, or None for units that only wrap a terminal tab."""
    name, _, suffix = unit.rpartition(".")
    if suffix not in ("scope", "service"):
        return None
    name = name.partition("@")[0]
    dbus_unit = DBUS_ACTIVATED_UNIT.match(name)
    if dbus_unit:
        return decode_systemd_escapes(dbus_unit.group(1))
    parts = name.split("-")
    if parts[0] != "app":
        return decode_systemd_escapes(name) if suffix == "service" else None
    parts = parts[1:]
    if suffix == "scope" and len(parts) > 1 and parts[-1].isalnum():
        parts = parts[:-1]
    # app[-<launcher>]-<id>: a dash inside the ID itself is escaped as \x2d.
    if len(parts) > 1:
        parts = parts[1:]
    return decode_systemd_escapes("-".join(parts))


def app_kind_and_label(app_id):
    if app_id in EDITOR_LABELS:
        return "vscode", EDITOR_LABELS[app_id]
    if app_id in BROWSER_LABELS:
        return "browser", BROWSER_LABELS[app_id]
    is_reverse_dns = app_id.count(".") >= 2
    return "app", app_id.rpartition(".")[2] if is_reverse_dns else app_id


def desktop_app(process):
    """(kind, label) of the desktop app whose cgroup holds this process, or None."""
    unit = app_unit(process.cgroup)
    app_id = app_id_from_unit(unit) if unit else None
    return app_kind_and_label(app_id) if app_id else None


def display_name(process):
    # Node names its main thread MainThread, which hides the program.
    if process.comm == "MainThread" and process.executable:
        return process.executable
    return process.comm
