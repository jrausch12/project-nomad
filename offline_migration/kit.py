"""Helpers for the offline kit. Execute only kits from a trusted source."""

import hashlib
import json
import re
import shutil
import subprocess
import tarfile
from contextlib import closing
from pathlib import Path, PurePosixPath

from pieces import Reader


def fail(message):
    raise ValueError(message)


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def write(path, obj):
    with Path(path).open("x", encoding="utf-8") as out:
        json.dump(obj, out, indent=2)
        out.write("\n")


def read(path):
    return json.loads(Path(path).read_text())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def space(path, needed):
    free = shutil.disk_usage(path).free
    if free < needed:
        fail(
            f"{path} needs {needed:,} bytes; {free:,} available. Stop and use larger media."
        )


def check_media(fs, largest):
    if fs.lower() in {"msdos", "vfat", "fat", "fat32"} and largest >= 2**32:
        fail("FAT single-file limit exceeded. Select another drive.")


def manifest(folder, verify, streamed=None):
    marker = folder / "manifest.json"
    items = {}
    for p in sorted(folder.rglob("*")):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            fail(f"Unexpected file type in kit: {p}")
        if p == marker or p.is_dir():
            continue
        key = p.relative_to(folder).as_posix()
        if not verify and streamed and key in streamed:
            if streamed[key][0] != p.stat().st_size:
                fail(f"Media write length mismatch for {key}")
            items[key] = streamed[key]
        else:
            items[key] = [p.stat().st_size, digest(p)]
    if streamed and streamed.keys() - items.keys():
        fail("A streamed archive disappeared before sealing")
    if verify:
        if read(marker) != {"version": 1, "files": items}:
            fail("Incomplete or damaged kit. Re-export to a fresh directory.")
    else:
        write(marker, {"version": 1, "files": items})


def remap(value, sources):
    """Match Linux path components, including the source in Docker short mounts."""
    for old in sorted(sources, key=len, reverse=True):
        if value == old or value.startswith((old + "/", old + ":")):
            return sources[old] + value[len(old) :]
    return value


def remap_env(data, sources):
    rows = []
    for line in data.splitlines(keepends=True):
        m = re.fullmatch(
            r"""(\s*(?:export\s+)?[\w]+\s*=\s*)(["']?)(/[^'"\n#]*?)\2([ \t]*(?:#[^\n]*)?)(\n?)""",
            line,
        )
        if m:
            prefix, quote, value, suffix, nl = m.groups()
            line = prefix + quote + remap(value, sources) + quote + suffix + nl
        rows.append(line)
    return "".join(rows)


def config_paths(config, sources):
    if config.get("Binds"):
        config["Binds"] = [remap(bind, sources) for bind in config["Binds"]]
    for mount in config.get("Mounts") or []:
        if mount.get("Type") == "bind":
            mount["Source"] = remap(mount["Source"], sources)
    if config.get("HostConfig"):
        config_paths(config["HostConfig"], sources)
    if config.get("Env"):
        new = []
        for entry in config["Env"]:
            key, sep, value = entry.partition("=")
            new.append(key + sep + remap(value, sources))
        config["Env"] = new
    return config


def archive_check(path):
    # Extraction always takes place in a new root. Reject links used as parents,
    # device nodes, and traversal. Absolute symlink payloads can be valid Linux
    # data and are preserved, but no incoming entry may write through them.
    with (
        closing(Reader(path)) as source,
        tarfile.open(fileobj=source, mode="r:") as arc,
    ):
        links, parents = set(), set()
        for item in arc:
            name = PurePosixPath(item.name)
            if (
                name.is_absolute()
                or ".." in name.parts
                or not (item.isdir() or item.isfile() or item.issym() or item.islnk())
            ):
                fail(f"Unsafe archive entry in {path.name}: {name}")
            if any(p in links for p in name.parents) or name in links:
                fail(f"Archive writes through a link: {name}")
            parents.update(name.parents)
            if item.issym() or item.islnk():
                if name in parents:
                    fail(f"Late link in archive: {name}")
                links.add(name)
            if item.islnk():
                target = PurePosixPath(item.linkname)
                if (
                    target.is_absolute()
                    or ".." in target.parts
                    or any(p in links for p in (target, *target.parents))
                ):
                    fail(f"Unsafe hard link in {path}: {name}")
        # tarfile can tolerate a missing trailer.
        end = arc.offset
    with closing(Reader(path)) as stream:
        stream.seek(end)
        if stream.read(1024) != bytes(1024):
            fail(f"Truncated tar archive: {path}")


def mysql(query):
    return run(
        "docker",
        "exec",
        "-i",
        "nomad_mysql",
        "sh",
        "-ec",
        'MYSQL_PWD="$MYSQL_PASSWORD" exec mysql --batch --raw -N -u"$MYSQL_USER" "$MYSQL_DATABASE"',
        input=query,
    )


def sqlstr(value):
    return "CONVERT(X'" + value.encode().hex() + "' USING utf8mb4)"


def key_values():
    return {
        "system.internetStatusTestUrl": "http://127.0.0.1:1",
        "autoUpdate.enabled": "false",
        "contentAutoUpdate.enabled": "false",
        "appAutoUpdate.enabled": "false",
    }


def rewrite_db(sources, scope, retained):
    changes = []
    for row in mysql(
        "SELECT id,HEX(container_config) FROM services WHERE container_config IS NOT NULL AND LENGTH(container_config)>0"
    ).splitlines():
        id_, encoded = row.split("\t")
        raw = bytes.fromhex(encoded).decode()
        if not raw:
            continue
        obj = json.loads(raw)
        if isinstance(obj, str):
            fail("Unsupported nested service configuration")
        if isinstance(obj, dict):
            new = json.dumps(config_paths(obj, sources))
            changes.append(
                f"UPDATE services SET container_config={sqlstr(new)} WHERE id={int(id_)}"
            )
    settings = key_values()
    if scope != "all":
        settings["rag.defaultIngestPolicy"] = "Manual"
        keep = ",".join(map(sqlstr, retained)) or "NULL"
        where = f"file_path NOT IN ({keep})" if retained else "1=1"
        changes.append(
            "UPDATE kb_ingest_state SET state='browse_only', chunks_embedded=0, active=0 WHERE "
            + where
        )
        # NOMAD treats this flag as a boot-time dispatch sentinel. With false,
        # a clean empty scope immediately queues the bundled documentation.
        settings["rag.docsEmbedded"] = "true"
    for k, v in settings.items():
        changes.append(
            f"INSERT INTO kv_store (\x60key\x60,value,created_at,updated_at) VALUES ({sqlstr(k)},{sqlstr(v)},NOW(),NOW()) ON DUPLICATE KEY UPDATE value={sqlstr(v)},updated_at=NOW()"
        )
    mysql("START TRANSACTION;\n" + ";\n".join(changes) + ";\nCOMMIT;")
