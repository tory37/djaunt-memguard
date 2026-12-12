"""Desktop alerts through notify-send. Nothing here waits: output is read when it arrives."""
import os
import subprocess

APP_NAME = "Djaunt MemGuard"
RECLAIM_ACTION = "reclaim"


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

    def stop(self, command):
        command.on_line = command.on_exit = None
        if command.process.poll() is None:
            command.process.terminate()

    def open_fds(self):
        return {command.fd: command for command in self.running if not command.output_ended}

    def collect_finished(self):
        for command in list(self.running):
            if command.finish_if_exited():
                self.running.remove(command)


class Notifier:
    def __init__(self, commands, log, on_reclaim_click):
        self.commands = commands
        self.log = log
        self.on_reclaim_click = on_reclaim_click
        self.current = None
        self.notification_id = None
        self.delivery_failed = False

    def send(self, title, body, urgency="normal", reclaim_label=None):
        """Replaces the previous alert. Each alert keeps at most one notify-send alive."""
        if self.current:
            self.commands.stop(self.current)
        options = [f"--app-name={APP_NAME}", f"--urgency={urgency}"]
        extras = ["--print-id"]
        if self.notification_id:
            extras.append(f"--replace-id={self.notification_id}")
        if reclaim_label:
            extras.append(f"--action={RECLAIM_ACTION}={reclaim_label}")
        message = [title, escape_markup(body)]

        def retry_plain(exit_code, _last_line):
            if exit_code != 0:
                self._start(["notify-send", *options, *message], self._mark_failure)

        self._start(["notify-send", *options, *extras, *message], retry_plain)

    def _start(self, command, on_exit):
        self.delivery_failed = False
        try:
            self.current = self.commands.start(command, self._read_line, on_exit)
        except OSError as error:
            self.current = None
            self.delivery_failed = True
            self.log(f"alert not shown: {error}")

    def _read_line(self, line):
        if line.isdigit():
            self.notification_id = int(line)
        elif line == RECLAIM_ACTION:
            self.on_reclaim_click()

    def _mark_failure(self, exit_code, _last_line):
        if exit_code != 0:
            self.delivery_failed = True
            self.log(f"alert not shown: notify-send exited {exit_code}")
