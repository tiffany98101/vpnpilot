"""Private interactive CLI transport. Authentication output is never logged.

Proton owns authentication and its normal session/keyring storage. We only send
user input to recognized prompts over an echo-disabled pseudoterminal. Neither
secrets nor raw CLI output are exposed in signals or command arguments.
"""

from __future__ import annotations

import contextlib
import os
import pty
import re
import signal
import subprocess
import termios
import time

from PyQt6.QtCore import QObject, QSocketNotifier, QTimer, pyqtSignal

from .cli import PROTONVPN_BIN

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PROMPT = re.compile(r"(?:^|[\r\n])(Password|2FA Token):\s*$", re.IGNORECASE)
_SUCCESS = re.compile(r"^Successfully signed in as '[^\r\n]+'\s*$", re.MULTILINE)
_GENERIC_FAILURE = (
    "Sign-in could not be completed. Check your connection and try again, "
    "or use the terminal command below for additional prompts."
)


def valid_username(username: str) -> bool:
    return (
        bool(username)
        and len(username) <= 254
        and not username.startswith("-")
        and all(char.isprintable() and not char.isspace() for char in username)
    )


class SignInSession(QObject):
    prompt_requested = pyqtSignal(str)  # "password" or "code", never CLI text
    finished = pyqtSignal(bool, str)  # success, fixed safe UI message

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        bin_path: str = PROTONVPN_BIN,
        timeout_seconds: float = 300,
    ) -> None:
        super().__init__(parent)
        self._bin = bin_path
        self._timeout_seconds = timeout_seconds
        self._process: subprocess.Popen | None = None
        self._master_fd: int | None = None
        self._notifier: QSocketNotifier | None = None
        self._buffer = ""
        self._waiting = False
        self._deadline = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)

    @property
    def active(self) -> bool:
        return self._process is not None

    def start(self, username: str) -> None:
        if self.active:
            return
        if not valid_username(username):
            self.finished.emit(False, "Enter a valid Proton username or email address.")
            return
        self._buffer = ""
        self._waiting = False
        slave_fd = None
        try:
            self._master_fd, slave_fd = pty.openpty()
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
            # No shell, no secrets in argv/environment, and no controlling
            # terminal inherited from the launching desktop/terminal.
            self._process = subprocess.Popen(
                [self._bin, "signin", "--totp", "--", username],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
                env={**os.environ, "TERM": "dumb", "NO_COLOR": "1", "LC_ALL": "C.UTF-8"},
            )
            os.set_blocking(self._master_fd, False)
            self._notifier = QSocketNotifier(self._master_fd, QSocketNotifier.Type.Read, self)
            self._notifier.activated.connect(self._read)
            self._deadline = time.monotonic() + self._timeout_seconds
            self._timer.start()
        except FileNotFoundError:
            self._finish(False, "Install the official Proton VPN CLI, then try again.")
        except (OSError, ValueError):
            self._finish(
                False, "Could not start Proton VPN sign-in. Try the terminal command below."
            )
        finally:
            if slave_fd is not None:
                os.close(slave_fd)

    def submit(self, secret: str) -> None:
        if not self.active or not self._waiting or self._master_fd is None:
            raise ValueError("No sign-in prompt is waiting for input.")
        if not secret or not all(c.isprintable() for c in secret) or len(secret.encode()) > 1024:
            raise ValueError("Enter a value of at most 1024 bytes without control characters.")
        payload = (secret + "\n").encode("utf-8")
        self._waiting = False
        try:
            if os.write(self._master_fd, payload) != len(payload):
                self._finish(False, "Could not send sign-in input. Please try again.")
        except OSError:
            self._finish(False, "Could not send sign-in input. Please try again.")

    def cancel(self) -> None:
        if self.active:
            self._finish(False, "Sign-in cancelled.")

    def _read(self, *_args) -> None:
        if self._master_fd is None:
            return
        # One bounded read per event-loop turn; a noisy CLI cannot monopolize
        # the UI. Keep only enough output to match a split prompt/error.
        try:
            data = os.read(self._master_fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            if self._notifier is not None:
                self._notifier.setEnabled(False)
            return
        self._buffer = _ANSI.sub("", self._buffer + data.decode("utf-8", errors="replace"))[-8192:]
        prompt = _PROMPT.search(self._buffer)
        if prompt and not self._waiting:
            self._buffer = ""
            self._waiting = True
            self.prompt_requested.emit("password" if prompt[1].lower() == "password" else "code")

    def _poll(self) -> None:
        if self._process is None:
            return
        returncode = self._process.poll()
        if returncode is not None:
            # Drain remaining buffered output before interpreting the exit.
            for _ in range(4):
                self._read()
            success = returncode == 0 and bool(_SUCCESS.search(self._buffer))
            self._finish(success, "Signed in successfully." if success else self._failure_message())
        elif time.monotonic() >= self._deadline:
            self._finish(False, "Sign-in timed out. Please try again.")

    def _failure_message(self) -> str:
        text = self._buffer.lower()
        if "already signed in" in text:
            return "Proton VPN is already signed in. Use Recheck now to refresh account status."
        if "authentication failed" in text:
            return "Sign-in failed. Check your Proton username and password, then try again."
        if "two-factor authentication code" in text:
            return "The two-factor code was not accepted. Try again with a new code."
        if "no such option: --totp" in text:
            return "Update the Proton VPN CLI or use the terminal command below to sign in."
        return _GENERIC_FAILURE

    def _finish(self, success: bool, message: str) -> None:
        self._timer.stop()
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._process is not None:
            if self._process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self._process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._process.wait(timeout=1)
            self._process = None
        if self._master_fd is not None:
            os.close(self._master_fd)
            self._master_fd = None
        self._buffer = ""
        self._waiting = False
        self.finished.emit(success, message)
