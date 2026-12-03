"""Modeless sign-in form backed by Proton's official interactive CLI."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Callable

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .signin import SignInSession, valid_username
from .state import AuthState, ConnectionInfo

EXPLANATION = (
    "Sign in with your Proton account. If you use two-factor authentication, "
    "you'll be asked for an authenticator or recovery code. "
    "VPNPilot sends these details to the official Proton VPN CLI and does not save them. "
    "Proton manages your account session."
)
EMAIL_PLACEHOLDER = "<email>"
RECHECK_INTERVAL_MS = 5000


def build_signin_command(last_email: str | None) -> str:
    return f"protonvpn signin {shlex.quote(last_email) if last_email else EMAIL_PLACEHOLDER}"


class SignInPanel(QDialog):
    def __init__(
        self,
        *,
        last_email: str | None,
        on_recheck: Callable[[], None],
        state_signal,
        session: SignInSession | None = None,
        on_signed_in: Callable[[], None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._on_recheck = on_recheck
        self._on_signed_in = on_signed_in or on_recheck
        self._state_signal = state_signal
        self._session = session if session is not None else SignInSession(self)
        self._prompt: str | None = None
        self._closing = False
        self.setWindowTitle("Sign in to Proton VPN")
        self.setModal(False)
        self.resize(500, 390)
        self._build_ui(last_email)

        self._session.prompt_requested.connect(self._on_prompt)
        self._session.finished.connect(self._on_finished)
        state_signal.connect(self._on_state_changed)
        self._timer = QTimer(self)
        self._timer.setInterval(RECHECK_INTERVAL_MS)
        self._timer.timeout.connect(self._fire_recheck)
        self._timer.start()
        QApplication.instance().aboutToQuit.connect(self._cleanup)

    def _build_ui(self, last_email: str | None) -> None:
        layout = QVBoxLayout(self)
        explanation = QLabel(EXPLANATION)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        form = QFormLayout()
        self.username_field = QLineEdit(last_email or "")
        self.username_field.setObjectName("usernameField")
        self.username_field.setPlaceholderText("Proton username or email")
        self.username_field.setMaxLength(254)
        form.addRow("Username or email", self.username_field)
        self.password_field = QLineEdit()
        self.password_field.setObjectName("passwordField")
        self.password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_field.setMaxLength(1024)
        self.password_field.returnPressed.connect(self._submit)
        form.addRow("Password", self.password_field)
        self.code_field = QLineEdit()
        self.code_field.setObjectName("codeField")
        self.code_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.code_field.setMaxLength(1024)
        self.code_field.returnPressed.connect(self._submit)
        self._code_label = QLabel("Authenticator / recovery code")
        form.addRow(self._code_label, self.code_field)
        self.code_field.hide()
        self._code_label.hide()
        layout.addLayout(form)

        self._status_label = QLabel(
            "Ready to sign in. Account status is also rechecked automatically."
        )
        self._status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)

        buttons = QHBoxLayout()
        self._cancel_btn = QPushButton("Cancel sign-in")
        self._cancel_btn.setObjectName("cancelButton")
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.clicked.connect(self._session.cancel)
        buttons.addWidget(self._cancel_btn)
        buttons.addStretch(1)
        self.signin_btn = QPushButton("Sign in")
        self.signin_btn.setObjectName("signinButton")
        self.signin_btn.setDefault(True)
        self.signin_btn.clicked.connect(self._submit)
        buttons.addWidget(self.signin_btn)
        layout.addLayout(buttons)

        fallback = QLabel(
            "Using a security key or another prompt? Cancel sign-in, then run this command "
            "in a terminal. VPNPilot will detect your sign-in."
        )
        fallback.setWordWrap(True)
        layout.addWidget(fallback)
        row = QHBoxLayout()
        self._cmd_field = QLineEdit(build_signin_command(last_email))
        self._cmd_field.setReadOnly(True)
        self._cmd_field.setCursorPosition(0)
        self.username_field.textChanged.connect(self._update_command)
        row.addWidget(self._cmd_field, 1)
        self._copy_btn = QPushButton("Copy")
        self._copy_btn.setObjectName("copyButton")
        self._copy_btn.clicked.connect(self._on_copy)
        row.addWidget(self._copy_btn)
        layout.addLayout(row)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("closeButton")
        close_btn.clicked.connect(self.close)
        footer.addWidget(close_btn)
        self._recheck_btn = QPushButton("Recheck now")
        self._recheck_btn.setObjectName("recheckButton")
        self._recheck_btn.clicked.connect(self._fire_recheck)
        footer.addWidget(self._recheck_btn)
        layout.addLayout(footer)

    def command_text(self) -> str:
        return self._cmd_field.text()

    def _update_command(self, text: str) -> None:
        self._cmd_field.setText(build_signin_command(text.strip()))
        self._cmd_field.setCursorPosition(0)

    def _on_copy(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.command_text())

    def _submit(self) -> None:
        if self._session.active:
            if self._prompt != "code":
                return
            secret = self.code_field.text()
            self.code_field.clear()
            try:
                self._session.submit(secret)
            except ValueError as exc:
                self._status_label.setText(str(exc))
                return
            if not self._session.active:
                return
            self._prompt = None
            self.code_field.setEnabled(False)
            self.signin_btn.setEnabled(False)
            self._status_label.setText("Verifying your code…")
            return
        username = self.username_field.text().strip()
        if not valid_username(username):
            self._status_label.setText("Enter a valid Proton username or email address.")
            self.username_field.setFocus()
            return
        if not self.password_field.text():
            self._status_label.setText("Enter your Proton account password.")
            self.password_field.setFocus()
            return
        self._set_busy(True)
        self._status_label.setText("Starting Proton VPN sign-in…")
        self._session.start(username)

    def _on_prompt(self, prompt: str) -> None:
        self._prompt = prompt
        if prompt == "password":
            secret = self.password_field.text()
            self.password_field.clear()
            try:
                self._session.submit(secret)
            except ValueError:
                self._session.cancel()
                self._status_label.setText(
                    "Enter a password without control characters and try again."
                )
                return
            if not self._session.active:
                return
            self._prompt = None
            self._status_label.setText("Signing in…")
        elif prompt == "code":
            self.password_field.clear()
            self._code_label.show()
            self.code_field.show()
            self.code_field.clear()
            self.code_field.setEnabled(True)
            self.code_field.setFocus()
            self.signin_btn.setText("Verify code")
            self.signin_btn.setEnabled(True)
            self._status_label.setText(
                "Enter your authenticator or recovery code. If retrying, use a new code."
            )

    def _set_busy(self, busy: bool) -> None:
        self.username_field.setEnabled(not busy)
        self.password_field.setEnabled(not busy)
        self._recheck_btn.setEnabled(not busy)
        self._copy_btn.setEnabled(not busy)
        self.signin_btn.setEnabled(not busy)
        self._cancel_btn.setEnabled(busy)
        if busy:
            self._timer.stop()
        else:
            self.signin_btn.setText("Sign in")
            self.code_field.hide()
            self._code_label.hide()
            if not self._closing:
                self._timer.start()

    def _on_finished(self, success: bool, message: str) -> None:
        self.password_field.clear()
        self.code_field.clear()
        self._prompt = None
        if self._closing:
            return
        self._set_busy(False)
        self._status_label.setText(message)
        if success:
            with contextlib.suppress(Exception):
                self._on_signed_in()
            self.accept()
        else:
            self.password_field.setFocus()

    def _fire_recheck(self) -> None:
        if self._session.active or self._closing:
            return
        with contextlib.suppress(Exception):
            self._on_recheck()

    def _on_state_changed(self, info: ConnectionInfo) -> None:
        if info.auth is AuthState.SIGNED_IN:
            self.accept()

    def _cleanup(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._timer.stop()
        self._session.cancel()
        self.password_field.clear()
        self.code_field.clear()
        with contextlib.suppress(TypeError, RuntimeError):
            self._state_signal.disconnect(self._on_state_changed)
        with contextlib.suppress(TypeError, RuntimeError):
            QApplication.instance().aboutToQuit.disconnect(self._cleanup)

    def done(self, result: int) -> None:
        # QDialog.accept/reject/Escape and window-manager Close all reach here.
        self._cleanup()
        super().done(result)
