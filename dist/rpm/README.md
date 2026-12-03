# Prebuilt RPM

This directory contains the prebuilt VPNPilot RPM for normal git-clone installs.

Version **0.6.0** is available for Fedora 45 (Python 3.15) and Fedora 44
(Python 3.14). Both packages support in-app password and authenticator or
recovery-code sign-in and require Proton VPN CLI 1.0.5 or later.
Security-key sign-in uses the terminal command shown in the app.

Normal users can install it from the repository root with:

```sh
./scripts/install-rpm.sh
```

Maintainers update the RPM in this directory when cutting a new release.

For a local review build from the current working tree, run `make rpm` from the
repository root. That produces an installable RPM in `dist/` without replacing
the prebuilt RPM in this directory.

The current Fedora 45 installer is `vpnpilot-0.6.0-4.fc45.noarch.rpm`. Verify it with
`sha256sum --check dist/rpm/SHA256SUMS` from the repository root.
