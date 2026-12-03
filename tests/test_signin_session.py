"""Exercise authentication transport with local fake CLIs, never Proton."""

from __future__ import annotations

import os
import sys
import textwrap

import pytest


@pytest.fixture
def fake_cli(tmp_path):
    def create(body):
        path = tmp_path / "fake-protonvpn"
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        path.chmod(0o700)
        return str(path)

    return create


def session_for(qtbot, path, **kwargs):
    from vpnpilot.signin import SignInSession

    session = SignInSession(bin_path=path, **kwargs)
    return session


def test_password_and_fragmented_2fa_retry(qtbot, fake_cli, caplog):
    path = fake_cli("""
        import getpass, os, sys, termios, time
        assert sys.argv[1:] == ['signin', '--totp', '--', 'user@example.com']
        assert not termios.tcgetattr(0)[3] & termios.ECHO
        assert getpass.getpass('Password: ') == 'private-password'
        for expected in ['bad-code', '123456']:
            os.write(1, b'2FA To')
            time.sleep(0.03)
            assert getpass.getpass('ken: ') == expected
            if expected == 'bad-code':
                print('Invalid two-factor authentication code. Please try again.')
        print("Successfully signed in as 'user@example.com'")
    """)
    session = session_for(qtbot, path)
    prompts = []
    responses = iter(["private-password", "bad-code", "123456"])

    def respond(prompt):
        prompts.append(prompt)
        session.submit(next(responses))

    session.prompt_requested.connect(respond)
    with qtbot.waitSignal(session.finished, timeout=4000) as result:
        session.start("user@example.com")
    assert result.args[0] is True
    assert prompts == ["password", "code", "code"]
    assert not session.active
    assert "private-password" not in caplog.text
    assert "123456" not in caplog.text


@pytest.mark.parametrize("returncode", [0, 1])
def test_unknown_output_never_reported_as_success_or_exposed(qtbot, fake_cli, returncode):
    path = fake_cli(f"""
        import sys
        print('private-password <a href="bad">secret</a>')
        sys.exit({returncode})
    """)
    session = session_for(qtbot, path)
    with qtbot.waitSignal(session.finished, timeout=3000) as result:
        session.start("user")
    assert result.args[0] is False
    assert "private-password" not in result.args[1]
    assert "<a" not in result.args[1]


def test_auth_failure_is_actionable_and_session_can_retry(qtbot, fake_cli):
    path = fake_cli("""
        import getpass, sys
        getpass.getpass('Password: ')
        print('Error: Authentication failed. Please check your username and password and try again.')
        sys.exit(1)
    """)
    session = session_for(qtbot, path)
    session.prompt_requested.connect(lambda _: session.submit("wrong"))
    for _ in range(2):
        with qtbot.waitSignal(session.finished, timeout=3000) as result:
            session.start("user")
        assert result.args[0] is False
        assert "password" in result.args[1].lower()


@pytest.mark.parametrize("action", ["cancel", "timeout"])
def test_cancel_and_timeout_reap_child(qtbot, fake_cli, action):
    path = fake_cli("""
        import time
        print('Password: ', end='', flush=True)
        time.sleep(60)
    """)
    session = session_for(qtbot, path, timeout_seconds=0.15 if action == "timeout" else 10)
    with qtbot.waitSignal(session.prompt_requested, timeout=2000):
        session.start("user")
    process = session._process
    with qtbot.waitSignal(session.finished, timeout=3000) as result:
        if action == "cancel":
            session.cancel()
    assert result.args[0] is False
    assert process.poll() is not None
    assert not session.active
    assert session._master_fd is None


def test_missing_cli_is_reported_without_crashing(qtbot):
    session = session_for(qtbot, "/nonexistent/protonvpn")
    with qtbot.waitSignal(session.finished) as result:
        session.start("user")
    assert result.args[0] is False
    assert "install" in result.args[1].lower()
    assert session._master_fd is None


@pytest.mark.parametrize("username", ["", "--help", "user\nother", "user\x00", "user name"])
def test_invalid_username_does_not_spawn(qtbot, username):
    session = session_for(qtbot, "/nonexistent/protonvpn")
    with qtbot.waitSignal(session.finished) as result:
        session.start(username)
    assert result.args[0] is False
    assert session._process is None
    assert "username" in result.args[1].lower()


def test_control_characters_in_secret_are_rejected(qtbot, fake_cli):
    path = fake_cli("""
        import getpass
        getpass.getpass('Password: ')
    """)
    session = session_for(qtbot, path)
    with qtbot.waitSignal(session.prompt_requested, timeout=2000):
        session.start("user")
    with pytest.raises(ValueError):
        session.submit("secret\nsecond-command")
    session.cancel()


def test_secret_is_not_accepted_before_a_known_prompt(qtbot, fake_cli):
    path = fake_cli("""
        import time
        time.sleep(60)
    """)
    session = session_for(qtbot, path)
    session.start("user")
    with pytest.raises(ValueError):
        session.submit("private-password")
    session.cancel()


def test_double_start_does_not_leak_first_process(qtbot, fake_cli):
    path = fake_cli("""
        import time
        time.sleep(60)
    """)
    session = session_for(qtbot, path)
    session.start("user")
    first = session._process
    session.start("other")
    assert session._process is first
    session.cancel()
    assert first.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(first.pid, 0)


def test_real_form_and_transport_complete_password_and_code(qtbot, fake_cli):
    from PyQt6.QtCore import QObject, pyqtSignal

    from vpnpilot.signin_panel import SignInPanel

    class Source(QObject):
        state_changed = pyqtSignal(object)

    path = fake_cli("""
        import getpass
        assert getpass.getpass('Password: ') == 'private-password'
        assert getpass.getpass('2FA Token: ') == '123456'
        print("Successfully signed in as 'user@example.com'")
    """)
    source = Source()
    session = session_for(qtbot, path)
    rechecks = []
    panel = SignInPanel(
        last_email="user@example.com",
        on_recheck=lambda: rechecks.append(True),
        state_signal=source.state_changed,
        session=session,
    )
    qtbot.addWidget(panel)
    panel.show()
    panel.password_field.setText("private-password")
    panel.signin_btn.click()
    qtbot.waitUntil(panel.code_field.isVisible, timeout=3000)
    assert panel.password_field.text() == ""
    panel.code_field.setText("123456")
    with qtbot.waitSignal(session.finished, timeout=3000) as result:
        panel.signin_btn.click()
    assert result.args[0] is True
    assert rechecks == [True]
    assert not panel.isVisible()
    assert panel.code_field.text() == ""


def test_real_form_shutdown_cleans_pending_child(qtbot, fake_cli):
    from PyQt6.QtCore import QObject, pyqtSignal

    from vpnpilot.signin_panel import SignInPanel

    class Source(QObject):
        state_changed = pyqtSignal(object)

    path = fake_cli("""
        import getpass, time
        getpass.getpass('Password: ')
        time.sleep(60)
    """)
    source = Source()
    session = session_for(qtbot, path)
    panel = SignInPanel(
        last_email="user",
        on_recheck=lambda: None,
        state_signal=source.state_changed,
        session=session,
    )
    qtbot.addWidget(panel)
    panel.password_field.setText("private-password")
    with qtbot.waitSignal(session.prompt_requested, timeout=3000):
        panel.signin_btn.click()
    process = session._process
    # Same cleanup slot connected to QApplication.aboutToQuit.
    panel._cleanup()
    assert not session.active
    assert process.poll() is not None
    assert panel.password_field.text() == ""
    assert source.receivers(source.state_changed) == 0
