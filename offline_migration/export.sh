#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_HOST=unix:///var/run/docker.sock PYTHONDONTWRITEBYTECODE=1
here=$(cd "$(dirname "$0")" && pwd)
root=/opt/project-nomad
scope=all
chunk=0
reference=
while (($#)); do
    case "$1" in
        --project) root=$(realpath "$2"); shift 2 ;;
        --debs) packages=$(realpath "$2"); shift 2 ;;
        --rag-scope) scope=$2; shift 2 ;;
        --chunk-bytes) chunk=$2; shift 2 ;;
        --reference) reference=$(realpath "$2"); shift 2 ;;
        --output)
            [[ ! -L $2 && ! -e $2 ]] || { echo "Output already exists: $2" >&2; exit 1; }
            dest=$(realpath -m "$2"); shift 2 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
: "${dest:?--output NEW-KIT-DIRECTORY required}" "${packages:?--debs DIRECTORY required}"
[[ $EUID == 0 && $(uname -m) == x86_64 && -f $packages/Packages ]]
[[ $scope == all || $scope == curated-only || $scope == none ]]
[[ -d $(dirname "$dest") && ! -e $dest && ! -L $dest ]] || { echo "Output path exists or parent missing"; exit 1; }
exec 9>/run/nomad-migration.lock
flock -n 9 || { echo "Another migration is active"; exit 1; }
work=$(mktemp -d /var/tmp/nomad-export.XXXXXXXX)
kit() { python3 "$here/cli.py" "$@"; }
kit plan "$root" "$dest" "$packages" "$scope" "$work/plan.json" "$chunk"
kit idle "$work/plan.json"
mkdir -m 700 -- "$dest"
cp -- "$work/plan.json" "$dest/"
cp -r -- "$packages" "$dest/debs"
mkdir "$dest/tools"
cp -- "$here/"{export.sh,restore.sh,prepare-debs.sh,cli.py,kit.py,inventory.py,rag.py,recover.py,target.py,pieces.py,verify_install.py} "$dest/tools/"
mkdir "$dest/collections"
cp -- "$here/../collections/kiwix-categories.json" "$dest/collections/"
cp -- "$here/../LICENSE" "$dest/"
guide="$here/README.md"
[[ -f $guide ]] || guide="$here/../README.md"
cp -- "$guide" "$dest/README.md"
if [[ -n $reference ]]; then cp -- "$reference" "$dest/source-verification.json"; fi
printf '%s\n' "$work" > "$dest/source-journal.txt"
restart() {
    result=$?
    trap - EXIT INT TERM
    python3 "$here/recover.py" "$work" || { echo "Source recovery needed: python3 $here/recover.py $work" >&2; exit 1; }
    if [[ -f $work/temporary-images ]]; then
        while IFS= read -r image; do docker image rm "$image" >/dev/null || echo "Retained temporary image $image" >&2; done < "$work/temporary-images"
    fi
    exit "$result"
}
trap restart EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
kit names "$work/plan.json" > "$work/order"
stop_one() {
    echo "$1" >> "$work/stopped"
    case "$1" in
        nomad_admin|nomad_updater|nomad_disk_collector)
            # The idle HTTP server and shell-loop sidecars can ignore SIGTERM.
            # Freeze their whole cgroups before cold-stopping backing stores.
            docker pause "$1" >/dev/null
            return ;;
    esac
    local signal=()
    if [[ $1 == nomad_translate ]]; then signal=(--signal SIGINT); fi
    docker stop --time 180 "${signal[@]}" "$1" >/dev/null
    if [[ $(docker inspect -f '{{.State.ExitCode}}' "$1") == 137 ]]; then
        echo "$1 was killed. Check its data and retry." >&2
        exit 1
    fi
}
while IFS= read -r name; do
    case "$name" in nomad_mysql|nomad_redis|nomad_qdrant) continue ;; esac
    stop_one "$name"
done < "$work/order"
kit frozen "$work/plan.json"
kit idle "$dest/plan.json"
kit save-rag "$dest"
for name in nomad_qdrant nomad_redis nomad_mysql; do
    if grep -Fxq "$name" "$work/order"; then stop_one "$name"; fi
done
kit snapshot-apps "$dest" "$work"
kit archive "$dest" "$work/data-hashes.json"
python3 "$here/recover.py" "$work"
mapfile -t ids < <(kit images "$dest/plan.json")
docker image save --platform linux/amd64 "${ids[@]}" | kit write-image-stream "$dest/images.tar" "$chunk" "$work/image-hashes.json"
kit seal "$dest" "$work/data-hashes.json" "$work/image-hashes.json"
echo "Completed kit at $dest"
