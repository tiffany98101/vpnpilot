# In-app sign-in

VPNPilot should let users sign in without manually copying a command. Keep the
existing Python/Qt stack and delegate authentication/session storage to Proton's
official CLI. The user requested implementation and a new installer; the choice
of an embedded form is the implementer's default.

## Approaches

- Embedded form driving CLI prompts (chosen default): password and optional
  authenticator/recovery code stay inside VPNPilot's UI. Adds prompt parsing.
- Launch an external terminal: handles arbitrary prompts but moves sign-in out
  of the app. Preserve a safely quoted command as fallback for security keys.
- Direct Proton API: requires owning session/security protocols; unnecessary.

## Behavior and constraints

Expose Sign in from the main window and existing tray entry. Mask secrets,
clear fields after submission and on dismissal, never persist or log secrets or
raw authentication output, and never pass secrets in argv or environment.
Run `protonvpn signin --totp -- USERNAME` on an echo-disabled private PTY; use
Qt notifications so the UI remains responsive. Support password, optional 2FA,
retry, missing CLI, bounded execution and cancel/close/application shutdown.
Only a recognized success message with exit 0 completes sign-in. Refresh account
state afterward and retain external-sign-in rechecks. Use generic allowlisted
failure messages rather than rendering provider output. No signout, automatic
connection, network changes, new runtime dependencies, or other proposed features.

Build version 0.6.0 as a Fedora noarch RPM. Automated tests use fake CLI programs;
real account authentication requires the user's credentials and is not performed.
