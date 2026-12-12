"""Desktop alerts through notify-send. Nothing here waits: output is read when it arrives."""
import os
import signal
import subprocess
import time

APP_NAME = "Djaunt MemGuard"
ANNOUNCEMENT_RETRY_SECONDS = 5


def escape_markup(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class BackgroundCommand:
    """A child whose output is collected without blocking."""

    def __init__(self, command, on_line=None, on_exit=None):
        self.on_line = on_line
        self.on_exit = on_exit
        self.last_line = ""
        self.buffer = b""
        self.process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.fd = self.process.stdout.fileno()
        os.set_blocking(self.fd, False)
        self.output_ended = False

    def read_available(self):
        try:
            chunk = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        if not chunk:
            self.output_ended = True
            return
        *lines, self.buffer = (self.buffer + chunk).split(b"\n")
        for line in lines:
            self.last_line = line.decode("utf-8", "replace").strip()
            if self.on_line:
                self.on_line(self.last_line)

    def finish_if_exited(self):
        exit_code = self.process.poll()
        if exit_code is None:
            return False
        if not self.output_ended:
            self.read_available()
        self.process.stdout.close()
        if self.on_exit:
            self.on_exit(exit_code, self.last_line)
        return True


class BackgroundCommands:
    def __init__(self):
        self.running = []

    def start(self, command, on_line=None, on_exit=None):
        started = BackgroundCommand(command, on_line, on_exit)
        self.running.append(started)
        return started

    def open_fds(self):
        return {command.fd: command for command in self.running if not command.output_ended}

    def collect_finished(self):
        for command in list(self.running):
            if command.finish_if_exited():
                self.running.remove(command)


class Notifier:
    """One replaceable alert for the current tier, plus announcements that nothing replaces."""

    def __init__(self, commands, log, on_click, clock=time.monotonic):
        self.commands = commands
        self.log = log
        self.on_click = on_click
        self.clock = clock
        self.current = None
        self.delivery_failed = False
        self.undelivered = []

    def send(self, alert):
        self.withdraw()
        options = [f"--app-name={APP_NAME}", f"--urgency={alert.urgency}"]
        message = [alert.title, escape_markup(alert.body)]
        button_names = {name for name, _, _ in alert.buttons}
        # --wait keeps notify-send alive, which is what lets withdraw() close the alert later.
        extras = ["--wait", *(f"--action={name}={label}" for name, label, _ in alert.buttons)]

        def click(line):
            if line in button_names:
                self.on_click(line)

        def retry_plain(exit_code, _last_line):
            if exit_code != 0:
                self._start(["notify-send", *options, *message], None, self._mark_failure)

        self._start(["notify-send", *options, *extras, *message], click, retry_plain)

    def withdraw(self):
        """Closes the current alert. Replacing it by ID instead would make GNOME show a banner even for a quiet update."""
        if not self.current:
            return
        self.current.on_line = self.current.on_exit = None
        if self.current.process.poll() is None:
            self.current.process.send_signal(signal.SIGINT)
        self.current = None

    def _start(self, command, on_line, on_exit):
        self.delivery_failed = False
        try:
            self.current = self.commands.start(command, on_line, on_exit)
        except OSError as error:
            self.current = None
            self.delivery_failed = True
            self.log(f"alert not shown: {error}")

    def _mark_failure(self, exit_code, _last_line):
        if exit_code != 0:
            self.delivery_failed = True
            self.log(f"alert not shown: notify-send exited {exit_code}")

    def announce(self, alert, on_delivered=lambda: None):
        """Shown on its own and never replaced. Tried again until notify-send accepts it."""
        command = [
            "notify-send", f"--app-name={APP_NAME}", f"--urgency={alert.urgency}", alert.title, escape_markup(alert.body),
        ]

        def check_delivery(exit_code, _last_line):
            if exit_code == 0:
                on_delivered()
            else:
                self._retry_later(alert, on_delivered, f"notify-send exited {exit_code}")

        try:
            self.commands.start(command, on_exit=check_delivery)
        except OSError as error:
            self._retry_later(alert, on_delivered, error)

    def _retry_later(self, alert, on_delivered, problem):
        self.log(f"not shown yet, will try again: {alert.title} ({problem})")
        self.undelivered.append((self.clock() + ANNOUNCEMENT_RETRY_SECONDS, alert, on_delivered))

    def retry_undelivered(self):
        due = [entry for entry in self.undelivered if entry[0] <= self.clock()]
        self.undelivered = [entry for entry in self.undelivered if entry not in due]
        for _, alert, on_delivered in due:
            self.announce(alert, on_delivered)
