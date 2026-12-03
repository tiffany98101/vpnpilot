from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_desktop_file_has_expected_launcher_fields():
    text = _read("packaging/vpnpilot.desktop")

    assert "[Desktop Entry]" in text
    assert "Name=VPNPilot" in text
    assert "Comment=Proton VPN tray controller for Fedora KDE" in text
    assert "Exec=vpnpilot" in text
    assert "Icon=vpnpilot" in text
    assert "Categories=Network;Utility;Qt;" in text
    assert "X-VPNPilot-Managed=true" in text
    assert "/home/" not in text


def test_packaging_icon_exists_and_is_svg():
    icon = ROOT / "packaging/icons/vpnpilot.svg"

    assert icon.exists()
    assert "<svg" in icon.read_text(encoding="utf-8")


def test_appstream_metadata_exists():
    text = _read("packaging/metainfo/vpnpilot.metainfo.xml")

    assert "<id>vpnpilot.desktop</id>" in text
    assert "<name>VPNPilot</name>" in text
    assert "not affiliated" in text


def test_local_install_scripts_are_executable_and_guard_overwrites():
    install = ROOT / "scripts/install-local.sh"
    uninstall = ROOT / "scripts/uninstall-local.sh"
    install_text = install.read_text(encoding="utf-8")
    uninstall_text = uninstall.read_text(encoding="utf-8")

    assert os.access(install, os.X_OK)
    assert os.access(uninstall, os.X_OK)
    assert "Refusing to overwrite unrelated file" in install_text
    assert "VPNPilot local launcher" in install_text
    assert "PYTHONPATH" in install_text
    assert "VPNPilot local launcher" in uninstall_text
    assert "sudo" not in install_text
    assert "sudo" not in uninstall_text


def test_rpm_spec_installs_desktop_icon_and_metainfo():
    text = _read("packaging/vpnpilot.spec")

    assert (ROOT / "packaging/vpnpilot.spec").exists()
    assert "packaging/vpnpilot.desktop" in text
    assert "packaging/icons/vpnpilot.svg" in text
    assert "packaging/metainfo/vpnpilot.metainfo.xml" in text
    assert "python3-pyqt6" in text
    assert "proton-vpn-cli" in text
    assert "Requires:       proton-vpn-cli" in text
    assert "BuildArch:      noarch" in text
    assert "%{_bindir}/vpnpilot" in text
    assert (ROOT / "packaging/vpnpilot.desktop").exists()
    assert (ROOT / "packaging/icons/vpnpilot.svg").exists()
    assert (ROOT / "packaging/metainfo/vpnpilot.metainfo.xml").exists()


def test_rpm_build_script_exists_and_is_executable():
    script = ROOT / "scripts/build-rpm.sh"
    text = script.read_text(encoding="utf-8")

    assert script.exists()
    assert os.access(script, os.X_OK)
    assert "set -euo pipefail" in text
    assert "rpmspec" in text
    assert "git archive" in text
    assert "rpmbuild -ba" in text
    assert "dist/rpm/" in text


def test_prebuilt_rpm_exists_for_clone_installs():
    rpm_dir = ROOT / "dist/rpm"
    rpms = sorted(rpm_dir.glob("vpnpilot-*.rpm"))

    assert rpm_dir.exists()
    assert rpms


def test_rpm_install_script_installs_prebuilt_rpm_only():
    script = ROOT / "scripts/install-rpm.sh"
    text = script.read_text(encoding="utf-8")

    assert script.exists()
    assert os.access(script, os.X_OK)
    assert "set -euo pipefail" in text
    assert "sudo dnf install" in text
    assert "rpmbuild" not in text
    assert not any(
        line.strip().startswith(("pip ", "python -m pip", "python3 -m pip"))
        for line in text.splitlines()
    )


@pytest.mark.parametrize("fedora_version", ["44", "45", "46"])
def test_rpm_install_script_selects_the_running_fedora_release(
    tmp_path, monkeypatch, fedora_version
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    wrapper = scripts / "install-rpm.sh"
    shutil.copy2(ROOT / "scripts/install-rpm.sh", wrapper)
    rpm_dir = tmp_path / "dist/rpm"
    rpm_dir.mkdir(parents=True)
    for version in ("44", "45"):
        (rpm_dir / f"vpnpilot-0.6.0-1.fc{version}.noarch.rpm").touch()

    for tool, command in {"rpm": 'echo "$TEST_FEDORA"', "sudo": 'echo "$*"'}.items():
        executable = scripts / tool
        executable.write_text(f"#!/bin/bash\n{command}\n")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{scripts}:{os.environ['PATH']}")
    monkeypatch.setenv("TEST_FEDORA", fedora_version)

    result = subprocess.run([wrapper], capture_output=True, text=True, check=False)

    if fedora_version == "46":
        assert result.returncode == 1
        assert "No prebuilt VPNPilot RPM for Fedora 46" in result.stderr
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == (
            f"dnf install ./dist/rpm/vpnpilot-0.6.0-1.fc{fedora_version}.noarch.rpm"
        )


def test_protonvpn_cli_fedora_helper_is_safe_and_executable():
    script = ROOT / "scripts/install-protonvpn-cli-fedora.sh"
    text = script.read_text(encoding="utf-8")

    assert script.exists()
    assert os.access(script, os.X_OK)
    assert "set -euo pipefail" in text
    assert "/etc/os-release" in text
    assert "protonvpn-stable-release" in text
    assert "RELEASE_SHA256_BY_FEDORA" in text
    assert "GPG_FINGERPRINT_BY_FEDORA" in text
    assert "sha256sum" in text
    assert "gpg --show-keys --with-colons --fingerprint" in text
    assert "dnf check-update --refresh" in text
    assert "sudo dnf install proton-vpn-cli" in text
    assert "credentials" in text


def test_github_actions_rpm_workflow_builds_and_publishes():
    workflow = ROOT / ".github/workflows/build-rpm.yml"
    text = workflow.read_text(encoding="utf-8")

    assert workflow.exists()
    assert "fedora:45" in text
    assert "pytest -q" in text
    assert "./scripts/build-rpm.sh" in text
    assert "actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4" in text
    assert "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4" in text
    assert "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093 # v4" in text
    assert "softprops/action-gh-release@3bb12739c298aeb8a4eeaf626c5b8d85266b0e65 # v2" in text
    assert "needs: rpm" in text
    assert "contents: write" in text
    assert "vpnpilot-rpms" in text
    assert "softprops/action-gh-release" in text
    assert "refs/tags/v" in text


def test_readme_mentions_local_install_logs_and_diagnostics():
    text = _read("README.md")

    assert "sudo dnf install ./vpnpilot-" in text
    assert "./scripts/install-rpm.sh" in text
    assert "scripts/install-local.sh" in text
    assert "scripts/uninstall-local.sh" in text
    assert "~/.local/state/vpnpilot/vpnpilot.log" in text
    assert "Copy Diagnostic Info" in text
    assert "does not use Proton branding" in text
