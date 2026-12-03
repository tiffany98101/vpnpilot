# Releasing VPNPilot

1. Update the version in `pyproject.toml`, `src/vpnpilot/__init__.py`, and `packaging/vpnpilot.spec`.
2. Run validation from the development environment:

   ```sh
   QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q
   .venv/bin/ruff check src tests
   git diff --name-only -- '*.py' | xargs -r .venv/bin/ruff format --check
   git diff --check
   ```

3. Build a local review RPM if RPM tooling is available:

   ```sh
   make rpm
   ```

   `make rpm` archives tracked files from the current working tree, so it is the right path for pre-commit review builds. It writes the binary RPM to `dist/` and uses `.rpmbuild/` as repo-local scratch.

4. Build the CI/release RPM and SRPM from committed release content:

   ```sh
   ./scripts/build-rpm.sh
   ```

   This helper uses the committed repository content and writes artifacts under `~/rpmbuild/`.

5. Commit the release changes.
6. Create and push a version tag:

   ```sh
   git tag vX.Y.Z
   git push origin main vX.Y.Z
   ```

7. GitHub Actions builds RPM and SRPM artifacts for the tag.
8. Tag builds attach the RPM and SRPM files to the GitHub Release for that tag.
9. Test the release on a clean Fedora 45 machine or VM:
   - Install with `sudo dnf install ./vpnpilot-*.rpm`.
   - Verify the desktop launcher starts VPNPilot.
   - Verify Proton VPN CLI is installed automatically by dnf when the dependency is resolvable.
   - If Proton VPN CLI is not installed, verify VPNPilot shows a clear runtime message that names Proton VPN CLI and explains how to install it.
   - Run `./scripts/install-protonvpn-cli-fedora.sh` on a clean Fedora system to verify the repository package and key pins.
   - Open Sign in from the main window and tray; verify both use the same dialog.
   - Sign in using your own account, including an authenticator/recovery code if
     required. Verify failed credentials allow retry and Close/Escape cancels.
   - For security keys, verify the dialog's terminal-command fallback.
   - Open the main window, click `Sync Servers`, and verify it refreshes Browse catalog state without changing the active VPN connection.
