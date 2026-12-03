#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

fedora_version="$(rpm --eval '%{?fedora}')"
if [[ -z "${fedora_version}" ]]; then
  echo "Could not determine the installed Fedora release." >&2
  exit 1
fi

shopt -s nullglob
rpms=(dist/rpm/vpnpilot-*.fc"${fedora_version}".*.rpm)
shopt -u nullglob

if (( ${#rpms[@]} == 0 )); then
  echo "No prebuilt VPNPilot RPM for Fedora ${fedora_version} in dist/rpm." >&2
  exit 1
fi

if (( ${#rpms[@]} > 1 )); then
  echo "Found multiple VPNPilot RPMs for Fedora ${fedora_version} in dist/rpm:" >&2
  printf '  %s\n' "${rpms[@]}" >&2
  exit 1
fi

sudo dnf install "./${rpms[0]}"
