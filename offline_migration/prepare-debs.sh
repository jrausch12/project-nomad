#!/usr/bin/env bash
# Run online with signed resolute Ubuntu and Docker CE APT sources configured.
set -euo pipefail
source /etc/os-release
[[ $ID == ubuntu && $VERSION_CODENAME == resolute && $(dpkg --print-architecture) == amd64 && $EUID == 0 ]]
out=$(realpath -m "${1:?supply a NEW package directory}")
mkdir -m 700 "$out"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
touch "$work/status"
mkdir "$work/partial"
packages=(docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
          iptables apparmor mount iproute2 kmod tar findutils util-linux coreutils bash python3)
apt-get update
apt-get -y --download-only --no-install-recommends -o Dir::State::status="$work/status" \
    -o Dir::Cache::archives="$work" install "${packages[@]}"
mv "$work"/*.deb "$out/"
cd "$out"
for deb in *.deb; do
    dpkg-deb -f "$deb"
    printf 'Filename: ./%s\nSize: %s\nSHA256: %s\n\n' "$deb" "$(stat -c %s "$deb")" "$(sha256sum "$deb" | cut -d' ' -f1)"
done > Packages
