# Migrate NOMAD offline

Use a connected source to export NOMAD to removable storage. On the disconnected target, install Docker from the bundled packages, load the saved images, and restore the application data onto a native Linux filesystem.

## Prepare the hosts and storage

- Use a single-host, rootful Docker installation on Linux amd64. For bundled Docker installation, prepare the packages on Ubuntu 26.04 (resolute) amd64 and use the same release and architecture on the target. On other Debian or Ubuntu amd64 targets, provision an empty local Docker engine with platform-aware image loading and Compose pull-policy support, then pass `--use-installed-engine` during restore.
- Boot the target with systemd. Supply Bash, Python 3.11 or later with its standard library, GNU tar, coreutils, util-linux (including `findmnt`, `flock` and `unshare`), dpkg and APT. Check for AVX if Offline Translate is installed. Allow for CPU inference when moving Ollama from a GPU host.
- Install the desired Supply Depot apps, offline resources, chat models and `nomic-embed-text:v1.5` on the source. Let model downloads and indexing finish. Use NOMAD’s Manual ingest setting to keep large ZIMs available for browsing while indexing selected documents.
- Review the running containers’ bind mounts and named or anonymous volumes. Include custom apps, SQLite files, MySQL and Redis data, Ollama blobs and manifests, Qdrant storage, and shared directories for books, maps and ZIMs. Pause external writers to these mounts. Plugin volumes, extra Docker networks, static IPs and custom host devices need separate migration arrangements.
- Choose a new kit directory on the mounted transfer drive and an unused project path on the target. Check free space for images, models, databases and archive overhead on the drive, plus extracted data and Docker image storage on the target. For dynamically sized VM disks, check free space on the physical host as well.
- Keep the drive private. The kit contains database passwords, application keys, vaults, private documents, vectors and container environment variables. Use trusted media and protect it in storage and transit. SHA-256 verification detects corruption. Observe the redistribution terms for downloaded content and models.

## Export from the connected source

Run these commands from the repository root. Set `PROJECT` to the installed NOMAD project directory, `MEDIA` to the transfer drive’s mount point, and `DEBS` to a new package directory whose parent already exists. Use absolute paths. Inspect the device and filesystem before exporting.

```bash
findmnt --mountpoint "${MEDIA:?set the transfer mount point}"
df -B1 "$MEDIA" "${PROJECT:?set the source project path}" "$(docker info --format '{{.DockerRootDir}}')"
```

Configure the signed Ubuntu and Docker CE repositories on the connected resolute preparation host. The package helper resolves dependencies against an empty package-status database. If you use a separate preparation host, copy its complete package directory to the source before exporting.

```bash
sudo bash offline_migration/prepare-debs.sh "${DEBS:?set a new package directory}"
```

Choose which existing vectors to carry. Every scope preserves the offline content library.

| `--rag-scope` | What to expect on restore |
| --- | --- |
| `all` (default) | Restore the cold Qdrant store, all collections, and the corresponding MySQL and Redis state. Use this for custom collections or Qdrant configuration. |
| `curated-only` | Restore existing vectors, IDs and payloads for indexed medical, survival and personal sources in NOMAD’s standard collection. Review custom labels before exporting. |
| `none` | Omit Qdrant storage, mark previously indexed sources browse-only and set Manual ingest. |

For a source-to-target comparison, set `REFERENCE` to a new file in a private, existing directory. Build the reference once the source is idle. To check semantic search, set `QUERY` to a question about an indexed document and `PASSAGE` to text present in that document. Add the same `--query "$QUERY" --match "$PASSAGE"` options to both verification commands. To check the answer and citation through Command Center, also supply `--chat-model "$MODEL"` with an installed local model.

```bash
sudo python3 -B offline_migration/verify_install.py --write "${REFERENCE:?set a private reference path}"
sudo bash offline_migration/export.sh --project "$PROJECT" --debs "$DEBS" \
    --output "$MEDIA/nomad-kit" --rag-scope all --reference "$REFERENCE"
```

Omit the reference command and `--reference` for an export without comparison. For media with a single-file size limit, request splitting before export, for example with `--chunk-bytes 2147483648`. Keep every part together. Unix ownership, permissions and links travel inside the tar archives.

Leave the exporter running while it checks for unfinished work, freezes Command Center, stops writers and takes cold copies of the backing stores. It recovers the source services, saves the pinned images and writes `manifest.json` on completion. Check source service health before disconnecting the drive.

## Restore on the disconnected target

Disconnect external networking before boot. Keep loopback and the local Docker bridge available. Mount the transfer drive read-only. Set `KIT` to the kit directory on that mount and `TARGET_PROJECT` to a new absolute path on a native Linux filesystem such as ext4.

```bash
sudo bash "${KIT:?set the mounted kit directory}/tools/restore.sh" \
    "$KIT" "${TARGET_PROJECT:?set a new project path}"
```

The bootstrap verifies kit hashes, checks space, ports, mount propagation and existing Docker data, then simulates package installation using the local repository. It restores bind mounts under the chosen project path or alongside it, reconnects named and anonymous volumes, and applies the remapped configuration to Compose and MySQL. Review custom launch links or external service URLs that referenced the old host. Keep durable custom app data in mounts so it survives later image replacements.

### WSL networking and mount propagation

Before booting a disconnected WSL target, stop other WSL workloads using the same ports. Preserve existing Windows settings and set these keys in the `[wsl2]` section of `%UserProfile%\.wslconfig`. Run `wsl.exe --shutdown` to apply them. They affect all distributions in the WSL utility VM.

```ini
[wsl2]
networkingMode=none
dnsTunneling=false
autoProxy=false
localhostForwarding=false
```

If automount is disabled, set `WINDOWS_DRIVE` to the transfer drive letter including its trailing colon and `MEDIA` to an available mount point in the guest. Run the following as root.

```bash
mkdir -p "${MEDIA:?set the guest mount point}"
mount -t drvfs "${WINDOWS_DRIVE:?set the transfer drive letter}" "$MEDIA" -o ro
KIT="$MEDIA/nomad-kit"
(cd "$KIT/tools" && python3 -B -c 'from verify_install import disconnected; disconnected()')
```

On WSL with a private root mount, append `--prepare-wsl-mount` to the restore command. This installs a systemd unit that makes the root mount shared before Docker starts, as required by the disk collector. Stop the target before reverting the host’s WSL networking settings. Reapply the disconnected settings before its next boot.

## Verify the restored installation

With the uplink still disabled, run the verification probe. If you exported an all-scope reference, compare against it using the same query, passage and optional chat model as on the source.

```bash
sudo python3 -B "$KIT/tools/verify_install.py" --require-disconnected \
    --compare "$KIT/source-verification.json"
```

Omit `--compare` when no reference was exported. For a reduced RAG scope, check retrieval against the retained selection. Whole-source vector counts and checkpoint comparisons apply to `all`.

Open Command Center on the restored port. Read a ZIM article, request a regional map, open the installed apps and check a known file or database record. List the local Ollama models and query an indexed document. Confirm that the expected passage is retrievable without an embedding job.

To run the tooling’s unit tests from a Linux checkout, use `python3 -B -m unittest discover -s offline_migration -v`.

## Recover from an interruption

- **Export:** Keep the partial kit and use a new output directory for a retry. If the source lost power while services were stopped, read the journal path from `source-journal.txt` in the partial kit. From the repository root, run `sudo python3 offline_migration/recover.py "$JOURNAL"` using that exact source-side journal directory. Check MySQL, Redis and the app statuses before retrying.
- **Restore:** Keep the journal directory printed by the bootstrap and any partial installation. Retry on a fresh target or a verified pre-restore snapshot. Back up existing data and obtain the operator’s explicit decision before replacing an installation.
