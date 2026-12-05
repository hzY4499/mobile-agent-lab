"""A long-lived ``adb shell`` used to avoid spawning one adb process per command.

Each command is written to the shell's stdin followed by a unique sentinel line
(``echo <token>:$?``); output is read until the sentinel arrives, which also yields
the exit status. Any problem (process died, write failed, timeout, garbled
sentinel) raises ``AdbShellError`` and kills the shell so the next call reopens it.
Callers are expected to fall back to the one-process-per-command path.
"""
import logging
import queue
import subprocess
import threading
import uuid
from typing import Callable, Optional, Tuple

from utils.step_timing import now


class AdbShellError(Exception):
    pass


class PersistentAdbShell:
    def __init__(self, device_id: Optional[str], adb: str = 'adb', open_timeout_s: float = 5.0,
                 popen: Callable = subprocess.Popen):
        self.device_id = device_id
        self.adb = adb
        self.open_timeout_s = open_timeout_s
        self._popen = popen
        self._proc = None
        self._lines: Optional[queue.Queue] = None
        self._lock = threading.Lock()
        self.opens = 0
        self.logger = logging.getLogger(__name__)

    def _argv(self):
        argv = [self.adb]
        if self.device_id:
            argv.extend(['-s', self.device_id])
        return argv + ['shell']

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _open(self):
        self.close()
        proc = self._popen(self._argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, bufsize=0)
        lines: queue.Queue = queue.Queue()

        def pump(stream=proc.stdout, sink=lines):
            try:
                for line in iter(stream.readline, b''):
                    sink.put(line)
            except (OSError, ValueError):
                pass
            sink.put(None)

        threading.Thread(target=pump, name='adb-shell-reader', daemon=True).start()
        self._proc, self._lines = proc, lines
        self.opens += 1
        # A shell that cannot echo back (device offline, unauthorized) is useless.
        self._run_locked('true', self.open_timeout_s)

    def close(self):
        proc, self._proc, self._lines = self._proc, None, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass

    def run(self, command: str, timeout: float) -> Tuple[int, str]:
        """Run ``command`` in the device shell and return ``(exit_status, output)``."""
        with self._lock:
            try:
                if not self.alive:
                    self._open()
                return self._run_locked(command, timeout)
            except AdbShellError:
                self.close()
                raise
            except Exception as error:
                self.close()
                raise AdbShellError(f'{type(error).__name__}: {error}') from error

    def _run_locked(self, command: str, timeout: float) -> Tuple[int, str]:
        nonce = uuid.uuid4().hex
        token = f'__VENUS_DONE_{nonce}__'
        # stdin of the command is /dev/null so it can never swallow the next request.
        # The token is split by "" in the request so an echoed request line cannot match.
        payload = f'{{ {command}\n}} </dev/null 2>&1; echo "__VENUS_DONE_""{nonce}__:$?"\n'
        try:
            self._proc.stdin.write(payload.encode('utf-8'))
            self._proc.stdin.flush()
        except (OSError, ValueError) as error:
            raise AdbShellError(f'write failed: {error}') from error
        deadline = now() + timeout
        output = []
        marker = (token + ':').encode()
        while True:
            remaining = deadline - now()
            if remaining <= 0:
                raise AdbShellError(f'timeout after {timeout}s')
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise AdbShellError(f'timeout after {timeout}s')
            if line is None:
                raise AdbShellError('adb shell exited')
            index = line.find(marker)
            if index < 0:
                output.append(line)
                continue
            output.append(line[:index])
            status = line[index + len(marker):].strip()
            if not status.isdigit():
                raise AdbShellError(f'bad sentinel status: {status!r}')
            return int(status), b''.join(output).decode('utf-8', errors='replace')
