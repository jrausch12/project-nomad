#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_HOST=unix:///var/run/docker.sock PYTHONDONTWRITEBYTECODE=1
here=$(cd "$(dirname "$0")" && pwd)
bundle=$(realpath "${1:?usage: restore.sh KIT [NEW-PROJECT-PATH]}")
root=${2:-/opt/project-nomad}
wsl_option=()
installed_engine=false
for option in "${@:3}"; do
    case "$option" in
        --prepare-wsl-mount)
            [[ $(uname -r) == *microsoft* && ! -e /etc/systemd/system/nomad-wsl-mount.service ]] || { echo "This option requires WSL without an existing NOMAD mount unit."; exit 1; }
            wsl_option=(--prepare-wsl-mount) ;;
        --use-installed-engine) installed_engine=true ;;
        *) echo "Unknown restore option: $option"; exit 2 ;;
    esac
done
[[ $EUID == 0 && $(uname -m) == x86_64 ]]
source /etc/os-release
[[ $(dpkg --print-architecture) == amd64 && ( $ID == ubuntu || $ID == debian ) ]] || { echo "Debian/Ubuntu amd64 required"; exit 1; }
if $installed_engine; then
    docker info >/dev/null
    docker compose create --help | grep -- '--pull' >/dev/null
    docker image load --help | grep -- '--platform' >/dev/null
elif [[ $ID != ubuntu || $VERSION_CODENAME != resolute ]]; then
    echo "Bundled packages require Ubuntu resolute. Use --use-installed-engine on a separately provisioned compatible Debian/Ubuntu engine."
    exit 1
fi
[[ -d /run/systemd/system ]] || { echo "Boot with systemd first"; exit 1; }
for cmd in bash python3 tar apt-get dpkg flock findmnt systemctl unshare; do command -v "$cmd" >/dev/null || { echo "Missing host prerequisite: $cmd"; exit 1; }; done
kit() { PYTHONDONTWRITEBYTECODE=1 python3 "$here/cli.py" "$@"; }
python3 -c 'import sqlite3, hashlib, ssl, tarfile, sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11 or newer required")'
kit verify "$bundle"
work=$(mktemp -d /var/tmp/nomad-restore.XXXXXXXX)
echo "Restore journal: $work"
trap 'echo "Restore stopped at line $LINENO. Preserve the journal at $work and all partial data. See the recovery section." >&2' ERR
exec 9>/run/nomad-migration.lock
flock -n 9
kit preflight "$bundle" "$root" "${wsl_option[@]}"
if ! $installed_engine; then
    mkdir -p "$work/lists/partial" "$work/cache/archives/partial"
    # Resolve from the verified local repository in an isolated network namespace.
    ln -s "$bundle/debs" "$work/debs"
    printf 'deb [trusted=yes] file:%s/debs ./\n' "$work" > "$work/local.list"
    opts=(-o "Dir::Etc::sourcelist=$work/local.list" -o Dir::Etc::sourceparts=-
          -o "Dir::State::lists=$work/lists" -o "Dir::Cache=$work/cache" -o APT::Sandbox::User=root
          -o Acquire::Languages=none -o APT::Install-Recommends=false --no-remove)
    unshare -n apt-get "${opts[@]}" update
    packages=(docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin iptables)
    # The archive includes these utilities for minimal installs. Requesting a
    # newer util-linux on an already provisioned host can displace its WSL
    # metapackage when optional matching packages are absent from the local repo.
    for base in apparmor mount iproute2 kmod python3 tar util-linux coreutils findutils bash; do
        if [[ $(dpkg-query -W -f='${db:Status-Status}' "$base" 2>/dev/null) != installed ]]; then
            packages+=("$base")
        fi
    done
    unshare -n apt-get "${opts[@]}" --simulate install "${packages[@]}" > "$work/apt-plan"
fi
if ((${#wsl_option[@]})); then
    (set -C; cat > /etc/systemd/system/nomad-wsl-mount.service <<'UNIT'
[Unit]
Description=Prepare WSL root mount for the NOMAD disk collector
Before=docker.service
[Service]
Type=oneshot
ExecStart=/usr/bin/mount --make-shared /
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
UNIT
    )
    systemctl daemon-reload
    systemctl enable --now nomad-wsl-mount.service
fi
if ! $installed_engine; then
    DEBIAN_FRONTEND=noninteractive unshare -n apt-get "${opts[@]}" -y install "${packages[@]}"
fi
systemctl start docker
docker compose version
kit read-image-stream "$bundle/images.tar" | docker image load
kit tag "$bundle"
kit unpack "$bundle" "$root"
compose=(docker compose -f "$root/compose.yml")
"${compose[@]}" create --pull never
kit apps "$bundle" "$root"
docker start nomad_mysql nomad_redis
if [[ -e $bundle/vectors.json ]]; then docker start nomad_qdrant; fi
kit configure "$bundle" "$root"
kit start "$bundle"
echo "Restored project in $root. Verify services and local content before connecting any uplink."
