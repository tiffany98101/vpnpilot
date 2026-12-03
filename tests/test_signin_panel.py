"""Tests for the sign-in panel."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QObject, pyqtSignal  # noqa: F401 (pyqtSignal used in class body)
from PyQt6.QtWidgets import QApplication

from vpnpilot.signin_panel import EMAIL_PLACEHOLDER, SignInPanel, build_signin_command
from vpnpilot.state import AuthState, ConnectionInfo, ConnState


class FakeSignalSource(QObject):
    state_changed = pyqtSignal(object)


@pytest.fixture
def qapp_instance():
    return QApplication.instance() or QApplication([])


def test_build_signin_command_uses_last_email():
    assert build_signin_command("a@b.com") == "protonvpn signin a@b.com"


def test_build_signin_command_falls_back_to_placeholder():
    assert build_signin_command(None) == f"protonvpn signin {EMAIL_PLACEHOLDER}"
    assert build_signin_command("") == f"protonvpn signin {EMAIL_PLACEHOLDER}"


def test_panel_shows_email_in_command(qapp_instance, qtbot):
    src = FakeSignalSource()
    panel = SignInPanel(
        last_email="user@example.com",
        on_recheck=lambda: None,
        state_signal=src.state_changed,
    )
    qtbot.addWidget(panel)
    assert panel.command_text() == "protonvpn signin user@example.com"


def test_copy_button_writes_command_to_clipboard(qapp_instance, qtbot):
    from PyQt6.QtWidgets import QPushButton

    src = FakeSignalSource()
    panel = SignInPanel(
        last_email="user@example.com",
        on_recheck=lambda: None,
        state_signal=src.state_changed,
    )
    qtbot.addWidget(panel)
    btn = panel.findChild(QPushButton, "copyButton")
    assert btn is not None
    btn.click()
    cb = qapp_instance.clipboard()
    assert cb.text() == "protonvpn signin user@example.com"


def test_recheck_button_invokes_callback(qapp_instance, qtbot):
    src = FakeSignalSource()
    callback = MagicMock()
    panel = SignInPanel(
        last_email=None,
        on_recheck=callback,
        state_signal=src.state_changed,
    )
    qtbot.addWidget(panel)
    from PyQt6.QtWidgets import QPushButton

    btn = panel.findChild(QPushButton, "recheckButton")
    assert btn is not None
    btn.click()
    callback.assert_called_once()


def test_panel_closes_on_signed_in_state(qapp_instance, qtbot):
    src = FakeSignalSource()
    panel = SignInPanel(
        last_email=None,
        on_recheck=lambda: None,
        state_signal=src.state_changed,
    )
    qtbot.addWidget(panel)
    panel.show()
    assert panel.isVisible()
    # Still signed out: nothing happens.
    src.state_changed.emit(ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT))
    assert panel.isVisible()
    # Signed in: panel auto-closes.
    src.state_changed.emit(
        ConnectionInfo(
            state=ConnState.DISCONNECTED,
            auth=AuthState.SIGNED_IN,
            account_email="user@example.com",
        )
    )
    assert not panel.isVisible()


def test_panel_does_not_close_on_unknown_auth(qapp_instance, qtbot):
    src = FakeSignalSource()
    panel = SignInPanel(
        last_email=None,
        on_recheck=lambda: None,
        state_signal=src.state_changed,
    )
    qtbot.addWidget(panel)
    panel.show()
    src.state_changed.emit(ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.UNKNOWN))
    assert panel.isVisible()


class FakeSession(QObject):
    prompt_requested = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self):
        super().__init__()
        self.active = False
        self.username = None
        self.responses = []

    def start(self, username):
        self.username = username
        self.active = True

    def submit(self, secret):
        self.responses.append(secret)

    def cancel(self):
        if self.active:
            self.active = False
            self.finished.emit(False, "Sign-in cancelled.")


def interactive_panel(qtbot):
    source = FakeSignalSource()
    session = FakeSession()
    recheck = MagicMock()
    panel = SignInPanel(
        last_email="user@example.com",
        on_recheck=recheck,
        state_signal=source.state_changed,
        session=session,
    )
    qtbot.addWidget(panel)
    panel.show()
    return panel, source, session, recheck


def test_form_sends_password_only_when_prompted_then_clears_it(qtbot):
    from PyQt6.QtWidgets import QLineEdit

    panel, _, session, recheck = interactive_panel(qtbot)
    assert panel.password_field.echoMode() == QLineEdit.EchoMode.Password
    panel.password_field.setText("private-password")
    panel.signin_btn.click()
    assert session.username == "user@example.com"
    assert session.responses == []
    assert not panel.username_field.isEnabled()
    session.prompt_requested.emit("password")
    assert session.responses == ["private-password"]
    assert panel.password_field.text() == ""
    panel._fire_recheck()
    recheck.assert_not_called()


def test_form_2fa_retry_and_success_refreshes_status(qtbot):
    panel, _, session, recheck = interactive_panel(qtbot)
    panel.password_field.setText("private-password")
    panel.signin_btn.click()
    session.prompt_requested.emit("password")
    for code in ["bad-code", "123456"]:
        session.prompt_requested.emit("code")
        assert panel.code_field.isVisible()
        panel.code_field.setText(code)
        panel.signin_btn.click()
        assert panel.code_field.text() == ""
    assert session.responses == ["private-password", "bad-code", "123456"]
    session.active = False
    session.finished.emit(True, "Signed in successfully.")
    recheck.assert_called_once()
    assert not panel.isVisible()
    assert not panel._timer.isActive()


@pytest.mark.parametrize("dismiss", ["close", "reject", "accept"])
def test_dismissing_form_cancels_and_clears_secrets(qtbot, dismiss):
    panel, source, session, _ = interactive_panel(qtbot)
    panel.password_field.setText("private-password")
    panel.signin_btn.click()
    panel.code_field.setText("123456")
    getattr(panel, dismiss)()
    assert not session.active
    assert panel.password_field.text() == ""
    assert panel.code_field.text() == ""
    assert not panel._timer.isActive()
    assert source.receivers(source.state_changed) == 0


def test_failed_form_allows_retry_and_username_edit_updates_fallback(qtbot):
    panel, _, session, _ = interactive_panel(qtbot)
    panel.username_field.setText("other@example.com")
    assert panel.command_text() == "protonvpn signin other@example.com"
    panel.password_field.setText("wrong")
    panel.signin_btn.click()
    session.active = False
    session.finished.emit(False, "Check your username and password.")
    assert panel.isVisible()
    assert panel.username_field.isEnabled()
    assert panel.password_field.text() == ""
    assert "password" in panel._status_label.text()
    panel.password_field.setText("retry")
    panel.signin_btn.click()
    assert session.active


def test_empty_form_does_not_launch_signin(qtbot):
    panel, _, session, _ = interactive_panel(qtbot)
    panel.signin_btn.click()
    assert not session.active
    assert "password" in panel._status_label.text().lower()


def test_transport_failure_does_not_leave_code_form_disabled(qtbot):
    panel, _, session, _ = interactive_panel(qtbot)
    panel.password_field.setText("password")
    panel.signin_btn.click()
    session.prompt_requested.emit("password")
    session.prompt_requested.emit("code")

    def failed_submit(_secret):
        session.active = False
        session.finished.emit(False, "Could not send sign-in input. Please try again.")

    session.submit = failed_submit
    panel.code_field.setText("123456")
    panel.signin_btn.click()
    assert panel.signin_btn.isEnabled()
    assert panel.signin_btn.text() == "Sign in"
    assert "could not send" in panel._status_label.text().lower()


def test_fallback_command_quotes_shell_metacharacters():
    import shlex

    username = "user;$(touch /tmp/should-not-exist)"
    assert shlex.split(build_signin_command(username)) == ["protonvpn", "signin", username]
