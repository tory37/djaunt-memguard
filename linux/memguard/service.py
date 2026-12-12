"""Installs the user service and CLI link, and the opt-in kernel thrash guard."""
import os
import subprocess
import sys

from .probe import read_text_or_none

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DAEMON = os.path.join(REPO_ROOT, "linux", "bin", "djt-memguardd")
DISPATCHER = os.path.join(REPO_ROOT, "bin", "djt-memguard")
UNIT_NAME = "djaunt-memguard.service"
SYSTEM_PYTHON = "/usr/bin/python3"

MIN_TTL_FILE = "/sys/kernel/mm/lru_gen/min_ttl_ms"
MIN_TTL_MS = 1000
TMPFILES_RULE = "/etc/tmpfiles.d/djaunt-memguard.conf"

# session.slice, not app.slice: where the distribution reserves memory for the
# session (Fedora: 250 MB), that slice is what gets it.
UNIT_TEMPLATE = """\
[Unit]
Description=Djaunt MemGuard memory-exhaustion early warning
StartLimitIntervalSec=0

[Service]
ExecStart={python} -s {daemon}
{environment}Restart=always
RestartSec=2
Slice=session.slice
OOMScoreAdjust=100

[Install]
WantedBy=default.target
"""


def service_python():
    # Not the resolved /usr/bin/python3.N, which a Python upgrade deletes.
    return SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else sys.executable


def unit_path():
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "systemd", "user", UNIT_NAME)


def link_path():
    return os.path.expanduser("~/.local/bin/djt-memguard")


def systemd_quote(text):
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def unit_text():
    custom_state_dir = os.environ.get("MEMGUARD_STATE_DIR")
    environment = ""
    if custom_state_dir:
        environment = f"Environment={systemd_quote(f'MEMGUARD_STATE_DIR={custom_state_dir}')}\n"
    # A literal $ in ExecStart would be read as a variable.
    daemon = systemd_quote(DAEMON).replace("$", "$$")
    return UNIT_TEMPLATE.format(
        python=systemd_quote(service_python()), daemon=daemon, environment=environment,
    )


def systemctl(*arguments, check=True):
    return subprocess.run(["systemctl", "--user", *arguments], check=check).returncode == 0


def is_our_link(path):
    return os.path.islink(path) and os.path.realpath(path) == os.path.realpath(DISPATCHER)


def link_cli():
    link = link_path()
    if is_our_link(link):
        return f"{link} already points here"
    if os.path.lexists(link):
        return f"left {link} alone: it is not ours. Run {DISPATCHER} instead"
    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(DISPATCHER, link)
    return f"linked {link}"


def install():
    path = unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as unit:
        unit.write(unit_text())
    systemctl("daemon-reload")
    systemctl("enable", UNIT_NAME)
    systemctl("restart", UNIT_NAME)
    print(f"running {UNIT_NAME}")
    print(link_cli())


def uninstall():
    path = unit_path()
    if os.path.exists(path):
        systemctl("disable", "--now", UNIT_NAME, check=False)
        os.remove(path)
        systemctl("daemon-reload", check=False)
        print(f"stopped and removed {UNIT_NAME}")
    else:
        print(f"{UNIT_NAME} is not installed")
    if is_our_link(link_path()):
        os.remove(link_path())
        print(f"removed {link_path()}")
    print("state and logs stay in place; the thrash guard, if on, needs uninstall-thrash-guard")


def thrash_guard_ms(path=MIN_TTL_FILE):
    """Current min_ttl_ms, or None on a kernel without the multi-gen LRU."""
    text = read_text_or_none(path)
    return int(text) if text else None


def confirm(question):
    print(f"{question} [y/N] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() == "y"


def install_thrash_guard():
    if thrash_guard_ms() is None:
        sys.exit(f"this kernel has no {MIN_TTL_FILE}")
    rule = f"w {MIN_TTL_FILE} - - - - {MIN_TTL_MS}"
    print("This stops the kernel from evicting memory used in the last second.")
    print("When that memory no longer fits, the kernel OOM-KILLS A PROCESS instead of freezing.")
    print("The kernel picks the process. It can be your editor, browser, or a build, and unsaved work in it is lost.")
    print(f"\nIt uses sudo to write {TMPFILES_RULE}, then applies it now and at every boot:\n\n  {rule}\n")
    if not confirm("Write and apply it?"):
        print("skipped")
        return
    subprocess.run(["sudo", "tee", TMPFILES_RULE], input=f"{rule}\n", text=True, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(["sudo", "systemd-tmpfiles", "--create", TMPFILES_RULE], check=True)
    print(f"thrash guard is on ({thrash_guard_ms()} ms). Undo: djt-memguard uninstall-thrash-guard")


def uninstall_thrash_guard():
    print(f"This uses sudo to delete {TMPFILES_RULE} and set {MIN_TTL_FILE} back to 0, the kernel default.")
    if not confirm("Remove it?"):
        print("skipped")
        return
    subprocess.run(["sudo", "rm", "-f", TMPFILES_RULE], check=True)
    subprocess.run(["sudo", "tee", MIN_TTL_FILE], input="0\n", text=True, stdout=subprocess.DEVNULL, check=True)
    print("thrash guard is off")
