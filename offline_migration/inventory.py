"""Build a cold-copy plan from Docker's effective configuration."""

import json
import re
from pathlib import Path

from kit import check_media, fail, mysql, run, space
from pieces import save

CORE = {"nomad_admin", "nomad_mysql", "nomad_redis"}
FACILITIES = {
    ("/", "/host", "nomad_disk_collector"),
    ("/var/run/docker.sock", "/var/run/docker.sock", "nomad_admin"),
    ("/var/run/docker.sock", "/var/run/docker.sock", "nomad_updater"),
    ("/var/run/docker.sock", "/var/run/docker.sock", "nomad_dozzle"),
}


def inspect(kind, *names):
    return json.loads(run("docker", "inspect", "--type", kind, *names))


def platform_id(container):
    """Platform-filtered saves retain the amd64 manifest, not its multiarch index."""
    descriptor = container.get("ImageManifestDescriptor") or {}
    platform = descriptor.get("platform", {})
    if platform and (platform.get("architecture"), platform.get("os")) != (
        "amd64",
        "linux",
    ):
        fail(f"Unsupported image platform for {container['Name']}: {platform}")
    return descriptor.get("digest") or container["Image"]


def build(root, dest, packages, scope, chunk=0):
    composed = json.loads(
        run(
            "docker",
            "compose",
            "--project-directory",
            root,
            "config",
            "--format",
            "json",
        )
    )
    core = {v["container_name"] for v in composed["services"].values()}
    if not CORE <= core:
        fail("Missing core services in Compose project")
    catalog = dict(
        row.split("\t")
        for row in mysql(
            "SELECT service_name,is_custom FROM services WHERE installed=1 AND is_link_tile=0"
        ).splitlines()
    )
    apps = set(catalog)
    rows = inspect("container", *sorted(core | apps))
    if not all(c["State"]["Status"] in ("running", "exited", "created") for c in rows):
        fail(
            "Finish or recover restarting, paused or unhealthy lifecycle operations first"
        )
    managed = {c["Id"] for c in rows}
    paths, volumes, images, nets = {root}, {}, {}, set()
    rag = None
    for c in rows:
        name = c["Name"][1:]
        hc = c["HostConfig"]
        if hc.get("VolumesFrom") or hc.get("Links") or hc.get("AutoRemove"):
            fail(f"Unsupported container lifecycle or shared namespace in {name}")
        if hc.get("Devices") or (hc.get("DeviceRequests") and name != "nomad_ollama"):
            fail(f"{name} requires an explicit host device")
        networks = c["NetworkSettings"]["Networks"]
        for net, ep in networks.items():
            if ep.get("IPAMConfig"):
                fail(f"Static IP in {name} requires manual network configuration")
            nets.add(net)
        ref = c["Config"]["Image"]
        if images.setdefault(ref, c["Image"]) != c["Image"]:
            fail(f"Image reference {ref} resolves to two running versions")
        for m in c["Mounts"]:
            src, target = m["Source"], m["Destination"]
            if name == "nomad_qdrant" and target == "/qdrant/storage":
                rag = src
            if (src, target, name) in FACILITIES:
                continue
            if m["Type"] == "volume":
                vol = inspect("volume", m["Name"])[0]
                if vol["Driver"] != "local" or vol.get("Options"):
                    fail(f"Unsupported volume driver/options for {m['Name']}")
                volumes[m["Name"]] = vol
            elif m["Type"] == "bind":
                forbidden = {
                    "/",
                    "/home",
                    "/root",
                    "/boot",
                    "/etc",
                    "/usr",
                    "/opt",
                    "/srv",
                    "/var",
                    "/mnt",
                    "/media",
                }
                special = any(
                    Path(src).is_relative_to(p)
                    for p in (
                        "/proc",
                        "/dev",
                        "/sys",
                        "/run",
                        "/var/lib/docker",
                        "/var/lib/containerd",
                    )
                )
                if (
                    not Path(src).is_absolute()
                    or Path(src).resolve() != Path(src)
                    or src in forbidden
                    or special
                ):
                    fail(f"Unsafe or symlinked bind source in {name}: {src}")
                paths.add(src)
            elif m["Type"] != "tmpfs":
                fail(f"Unsupported mount type in {name}")
    roots = [
        p
        for p in sorted(paths)
        if not any(Path(other) in Path(p).parents for other in paths)
    ]
    if any(Path(dest).is_relative_to(p) for p in roots):
        fail("Kit destination lies under a source bind")
    records = [{"source": p, "kind": "bind"} for p in roots]
    records += [
        {"source": v["Mountpoint"], "kind": "volume", "name": n}
        for n, v in volumes.items()
    ]
    size = 0
    for i, item in enumerate(records):
        p = Path(item["source"])
        if not (p.is_dir() or p.is_file()):
            fail(f"Missing or special source mount: {p}")
        item["file"] = p.is_file()
        item["tar"] = f"data-{i:03}.tar"
        item["bytes"] = int(run("du", "-sb", "--", p).split()[0])
        size += item["bytes"]
    others = set(run("docker", "ps", "-q", "--no-trunc").split()) - managed
    for c in inspect("container", *others) if others else []:
        for m in c["Mounts"]:
            if m.get("RW") and any(
                Path(m["Source"]).is_relative_to(r["source"])
                or Path(r["source"]).is_relative_to(m["Source"])
                for r in records
            ):
                fail(f"Unmanaged writer shares a source mount: {c['Name']}")
    for n in nets:
        if n != composed["networks"]["default"]["name"]:
            fail(f"Unsupported external Docker network {n}")
    image_bytes = sum(i["Size"] for i in inspect("image", *set(images.values())))
    custom = [name for name, flag in catalog.items() if flag == "1"]
    if custom:
        changes = sum(
            int(
                run(
                    "docker",
                    "container",
                    "inspect",
                    "--size",
                    "-f",
                    "{{.SizeRw}}",
                    name,
                )
            )
            for name in custom
        )
        space(
            Path(run("docker", "info", "-f", "{{.DockerRootDir}}")),
            changes * 2 + 128 * 1024**2,
        )
        image_bytes += changes
    pkg_bytes = int(run("du", "-sb", packages).split()[0])
    curated_bytes = 0
    if scope == "curated-only" and rag:
        from rag import selected

        for _, line in selected():
            if chunk and len(line) > chunk:
                fail("A single vector record exceeds the selected chunk size")
            curated_bytes += len(line)
    needed = (
        int((size + image_bytes + pkg_bytes + curated_bytes) * 1.15) + 512 * 1024**2
    )
    space(Path(dest).parent, needed)
    fs = run("findmnt", "-n", "-o", "FSTYPE", "-T", Path(dest).parent)
    if fs in {"9p", "drvfs"}:
        device = run("findmnt", "-n", "-o", "SOURCE", "-T", Path(dest).parent)
        match = re.match(r"^([A-Za-z]):", device)
        if not match:
            fail("Cannot determine the backing Windows volume filesystem")
        fs = run(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Volume -DriveLetter {match[1]}).FileSystem",
        ).lower()
        if fs not in {"ntfs", "exfat", "refs", "fat32", "fat"}:
            fail(f"Unsupported Windows filesystem: {fs}")
    largest = max(image_bytes, curated_bytes, *(r["bytes"] for r in records))
    if chunk < 0 or (0 < chunk < 1024**2):
        fail("Use chunk size 0 or at least 1048576 bytes")
    check_media(fs, min(chunk, largest) if chunk else largest)
    return dict(
        compose=composed,
        core=sorted(core),
        custom=custom,
        containers=rows,
        records=records,
        images=images,
        volume_info=volumes,
        project=root,
        rag=rag,
        scope=scope,
        required=needed,
        image_bytes=image_bytes,
        chunk=chunk,
    )


def archive(plan, directory):
    hashes = {}
    for r in plan["records"]:
        src = Path(r["source"])
        excludes = []
        if (
            plan["scope"] != "all"
            and plan["rag"]
            and Path(plan["rag"]).is_relative_to(src)
        ):
            rel = Path(plan["rag"]).relative_to(src)
            excludes = ["--exclude=./" + str(rel)] if rel.parts else ["--exclude=./*"]
        parent, member = (src.parent, src.name) if r["file"] else (src, ".")
        hashes.update(
            save(
                [
                    "tar",
                    "--create",
                    "--blocking-factor=2048",
                    "--file",
                    "-",
                    "--numeric-owner",
                    "--acls",
                    "--xattrs",
                    "--sparse",
                    *excludes,
                    "-C",
                    parent,
                    member,
                ],
                directory / r["tar"],
                plan["chunk"],
            )
        )
    return hashes
