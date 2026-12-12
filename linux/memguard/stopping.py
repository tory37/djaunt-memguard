"""Ends one target: SIGTERM, then SIGKILL for what is left. Never signals a recycled PID."""
import os
import select
import signal
import time


class PidfdSignaller:
    """The only place outside reclaim that signals a process."""

    def open(self, process):
        return os.pidfd_open(process.pid)

    def send(self, _process, pidfd, signal_number):
        signal.pidfd_send_signal(pidfd, signal_number)


class StopRun:
    """Holds a pidfd per process. Each start time is checked after its pidfd is
    opened, so the process that was chosen is the one that gets the signal."""

    def __init__(self, target, scanner, signaller=None):
        self.target = target
        self.signaller = signaller or PidfdSignaller()
        self.pidfds = {}
        self.processes = {}
        for process in target.processes:
            try:
                pidfd = self.signaller.open(process)
            except OSError:
                continue
            if scanner.start_ticks(process.pid) != process.start_ticks:
                os.close(pidfd)
                continue
            self.pidfds[process.pid] = pidfd
            self.processes[process.pid] = process

    def request_exit(self):
        """Returns how many processes got SIGTERM."""
        return self._signal([process.pid for process in self.target.first_wave], signal.SIGTERM)

    def kill_survivors(self):
        return self._signal(self.survivors(), signal.SIGKILL)

    def _signal(self, pids, signal_number):
        signalled = 0
        for pid in pids:
            if pid not in self.pidfds:
                continue
            try:
                self.signaller.send(self.processes[pid], self.pidfds[pid], signal_number)
                signalled += 1
            except OSError:
                continue
        return signalled

    def survivors(self):
        poller = select.poll()
        for pidfd in self.pidfds.values():
            poller.register(pidfd, select.POLLIN)
        exited = {pidfd for pidfd, _ in poller.poll(0)}
        return [pid for pid, pidfd in self.pidfds.items() if pidfd not in exited]

    def wait(self, seconds):
        """Returns True once everything has exited."""
        deadline = time.monotonic() + seconds
        while self.survivors():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def close(self):
        for pidfd in self.pidfds.values():
            os.close(pidfd)
        self.pidfds = {}


def stop_and_wait(target, scanner, grace_seconds):
    """Returns (processes signalled, whether all of them are gone)."""
    run = StopRun(target, scanner)
    try:
        signalled = run.request_exit()
        if not run.wait(grace_seconds):
            run.kill_survivors()
        return signalled, run.wait(2)
    finally:
        run.close()
