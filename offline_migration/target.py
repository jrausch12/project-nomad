"""Restore only onto unoccupied paths, volumes and a private local Docker engine."""

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import rag
from inventory import platform_id
from kit import (
    archive_check,
    config_paths,
    fail,
    read,
    remap,
    remap_env,
    rewrite_db,
    run,
    space,
    write,
)
from pieces import feed, parts


def ancestor(p):
    while not p.exists():
        p = p.parent
    return p


def endpoint(method, path, body):
    conn = http.client.HTTPConnection("localhost", timeout=120)
    conn.sock = socket.socket(socket.AF_UNIX)
    socket_url = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    if not socket_url.startswith("unix:///"):
        fail("A local Unix Docker socket is required")
    conn.sock.connect(socket_url.removeprefix("unix://"))
    try:
        conn.request(
            method, path, json.dumps(body), {"Content-Type": "application/json"}
        )
        res = conn.getresponse()
        if res.status >= 300:
            fail(
                f"Docker {path} failed: {res.status} {res.read(300).decode(errors='replace')}"
            )
    finally:
        conn.close()


def destinations(plan, root):
    if not root.is_absolute() or root == Path("/") or root != root.resolve():
        fail("Specify a new absolute project path with no symlink components")
    mapping = {plan["project"]: str(root)}
    for r in plan["records"]:
        if r["kind"] == "bind" and r["source"] != plan["project"]:
            # Relocate formerly external bind roots into the private destination.
            mapping[r["source"]] = str(root.parent / (root.name + "-" + r["tar"][:-4]))
    return mapping


def preflight(plan, root, folder, prepare_wsl=False):
    mapping = destinations(plan, root)
    used = {}

    def reserve(where, size):
        parent = ancestor(where)
        dev = parent.stat().st_dev
        base, total = used.get(dev, (parent, 0))
        used[dev] = base, total + size
        fs = run("findmnt", "-n", "-o", "FSTYPE", "-T", parent)
        if fs not in {"ext4", "xfs", "btrfs", "zfs"}:
            fail(f"Restore requires a native Linux filesystem, found {fs} at {parent}")

    for dst in mapping.values():
        if os.path.lexists(dst):
            fail(
                f"Existing installation or data at {dst}. Back up and verify it, then select a fresh path/host."
            )
    for r in plan["records"]:
        archive_check(folder / r["tar"])
        dst = (
            Path(mapping[r["source"]])
            if r["kind"] == "bind"
            else Path("/var/lib/docker")
        )
        reserve(
            dst,
            max(r["bytes"], sum(p.stat().st_size for p in parts(folder / r["tar"]))),
        )
    # Docker's image store can be split between /var/lib/docker and /var/lib/containerd.
    for path in ["/var/lib/docker", "/var/lib/containerd"]:
        reserve(
            Path(path),
            plan["image_bytes"]
            + sum(p.stat().st_size for p in parts(folder / "images.tar")),
        )
    for parent, size in used.values():
        space(parent, int(size * 1.10) + 512 * 1024**2)
    if any(c["Name"] == "/nomad_translate" for c in plan["containers"]):
        if "avx" not in Path("/proc/cpuinfo").read_text().split():
            fail("Offline Translate needs CPU AVX")
    for c in plan["containers"]:
        for endpoint_, ports in (c["HostConfig"]["PortBindings"] or {}).items():
            for binding in ports or []:
                ip = binding.get("HostIp") or "0.0.0.0"
                with socket.socket(
                    socket.AF_INET6 if ":" in ip else socket.AF_INET,
                    socket.SOCK_DGRAM
                    if endpoint_.endswith("/udp")
                    else socket.SOCK_STREAM,
                ) as s:
                    s.bind((ip, int(binding["HostPort"])))
        for m in c["Mounts"]:
            if m.get("Propagation") in {"rslave", "rshared", "shared", "slave"}:
                path = Path(remap(m["Source"], mapping))
                prop = run("findmnt", "-n", "-o", "PROPAGATION", "-T", ancestor(path))
                if "shared" not in prop and not (
                    "slave" in prop and "slave" in m["Propagation"]
                ):
                    if (
                        prepare_wsl
                        and path == Path("/")
                        and "microsoft" in os.uname().release.lower()
                    ):
                        continue
                    fail(
                        f"{path} propagation is {prop}; {m['Propagation']} required by {c['Name']}"
                    )
    empty_engine()


def empty_engine():
    if Path("/var/run/docker.sock").exists():
        if run("docker", "info", "-f", "{{.DockerRootDir}}") != "/var/lib/docker":
            fail("A non-default Docker storage root needs a separate capacity check")
        for args in [
            ("ps", "-aq"),
            ("volume", "ls", "-q"),
            ("image", "ls", "-aq"),
            ("network", "ls", "--filter", "type=custom", "-q"),
        ]:
            if run("docker", *args):
                fail(
                    "Target Docker engine contains existing data. Use a fresh engine after backing up."
                )
    elif any(
        p.exists() and any(p.iterdir())
        for p in map(Path, ["/var/lib/docker", "/var/lib/containerd"])
    ):
        fail(
            "Existing inactive Docker/containerd storage. Back it up and choose a fresh target."
        )


def unpack(plan, root, folder):
    mapping = destinations(plan, root)
    for r in plan["records"]:
        if r["kind"] == "volume":
            v = plan["volume_info"][r["name"]]
            args = ["docker", "volume", "create", "--driver", "local"]
            nonce = uuid.uuid4().hex
            for k, val in (v.get("Labels") or {}).items():
                args += ["--label", k + "=" + val]
            run(*args, "--label", "nomad.migration.owner=" + nonce, r["name"])
            created = json.loads(run("docker", "volume", "inspect", r["name"]))[0]
            if created["Labels"].get("nomad.migration.owner") != nonce:
                fail(f"Volume {r['name']} already exists")
            dst = Path(created["Mountpoint"])
            if any(dst.iterdir()):
                fail(f"Volume {r['name']} is occupied")
        else:
            dst = Path(mapping[r["source"]])
            if not r["file"]:
                dst.mkdir(mode=0o700, parents=True)
        if r["file"]:
            with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
                feed(
                    [
                        "tar",
                        "--extract",
                        "--numeric-owner",
                        "--same-permissions",
                        "--acls",
                        "--xattrs",
                        "-C",
                        tmp,
                        "-f",
                        "-",
                    ],
                    folder / r["tar"],
                )
                os.link(Path(tmp) / Path(r["source"]).name, dst)
            continue
        feed(
            [
                "tar",
                "--extract",
                "--numeric-owner",
                "--same-owner",
                "--same-permissions",
                "--acls",
                "--xattrs",
                "-C",
                dst,
                "-f",
                "-",
            ],
            folder / r["tar"],
        )
    env = root / ".env"
    if env.exists():
        if env.is_symlink():
            fail("Unsupported .env symlink")
        env.write_text(remap_env(env.read_text(), mapping))
    comp = plan["compose"]
    for service in comp["services"].values():
        service["pull_policy"] = "never"
        live = next(
            c for c in plan["containers"] if c["Name"][1:] == service["container_name"]
        )
        if "@" in service["image"] or service["image"].startswith("sha256:"):
            service["image"] = platform_id(live)
        mounts = service.setdefault("volumes", [])
        for m in live["Mounts"]:
            if m["Type"] != "volume":
                continue
            key = "restored_" + m["Name"]
            comp.setdefault("volumes", {})[key] = {"name": m["Name"], "external": True}
            existing = next(
                (v for v in mounts if v["target"] == m["Destination"]), None
            )
            if existing:
                existing["source"] = key
            else:
                mounts.append(
                    {
                        "type": "volume",
                        "source": key,
                        "target": m["Destination"],
                        "read_only": not m["RW"],
                    }
                )
        for m in service.get("volumes", []):
            if m["type"] == "bind":
                m["source"] = remap(m["source"], mapping)
        env = service.get("environment", {})
        for k, val in env.items():
            if isinstance(val, str):
                env[k] = remap(val, mapping)
        if service["container_name"] == "nomad_admin":
            env["INTERNET_STATUS_TEST_URL"] = "http://127.0.0.1:1"
            local = {
                "localhost",
                "127.0.0.1",
                "::1",
                "host.docker.internal",
                *comp["services"],
            }
            local.update(c["Name"][1:] for c in plan["containers"])
            for c in plan["containers"]:
                for net in c["NetworkSettings"]["Networks"].values():
                    local.update(net.get("Aliases") or [])
            env["NO_PROXY"] = env["no_proxy"] = ",".join(sorted(local))
            for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
                env[key] = "http://127.0.0.1:1"
            for port in service.get("ports", []):
                if str(port["target"]) == str(env.get("PORT", "8080")):
                    host = port.get("host_ip") or "127.0.0.1"
                    if host in {"0.0.0.0", "::"}:
                        host = "127.0.0.1"
                    if ":" in host:
                        host = f"[{host}]"
                    env["URL"] = f"http://{host}:{port['published']}"

    # Compose processes dollars even inside JSON strings.
    def escape(obj):
        if isinstance(obj, dict):
            return {k: escape(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [escape(v) for v in obj]
        return obj.replace("$", "$$") if isinstance(obj, str) else obj

    for name in (
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "compose.override.yml",
        "compose.override.yaml",
        "docker-compose.override.yml",
        "docker-compose.override.yaml",
    ):
        old = root / name
        if os.path.lexists(old):
            backup = root / (name + ".source")
            if os.path.lexists(backup):
                fail(f"Conflicting archived configuration {backup}")
            old.rename(backup)
    write(root / "compose.yml", escape(comp))


def create_apps(plan, root, snapshots=None):
    sources = destinations(plan, root)
    for c in plan["containers"]:
        name = c["Name"][1:]
        if name in plan["core"]:
            continue
        body = config_paths(c["Config"].copy(), sources)
        body["Image"] = platform_id(c)
        if snapshots and name in snapshots:
            snapshot = snapshots[name]
            if run("docker", "image", "inspect", "-f", "{{.Id}}", snapshot) != snapshot:
                fail(f"Missing writable-layer snapshot for {name}")
            body["Labels"] = {
                **(body.get("Labels") or {}),
                "nomad.migration.base-image": body["Image"],
            }
            body["Image"] = snapshot
        hc = config_paths(c["HostConfig"].copy(), sources)
        # Bare destinations in Binds and unnamed structured Mounts both
        # request new anonymous volumes. Resolve each against the live mount.
        live_volumes = {
            m["Destination"]: m["Name"] for m in c["Mounts"] if m["Type"] == "volume"
        }
        binds = [
            b if ":" in b else live_volumes[b] + ":" + b for b in hc.get("Binds") or []
        ]
        for m in hc.get("Mounts") or []:
            if m["Type"] == "volume":
                m["Source"] = live_volumes[m["Target"]]
        mounted = {b.split(":")[1] for b in binds}
        mounted.update(m.get("Target") for m in hc.get("Mounts") or [])
        for m in c["Mounts"]:
            if m["Type"] == "volume" and m["Destination"] not in mounted:
                binds.append(
                    m["Name"] + ":" + m["Destination"] + (":rw" if m["RW"] else ":ro")
                )
        hc["Binds"] = binds
        if name == "nomad_ollama" and (
            hc.get("DeviceRequests") or hc.get("Runtime") == "nvidia"
        ):
            print("Restoring Ollama with CPU inference", flush=True)
            hc["DeviceRequests"] = []
            hc["Runtime"] = "runc"
        body["HostConfig"] = hc
        body["NetworkingConfig"] = {
            "EndpointsConfig": {
                n: {"Aliases": e.get("Aliases") or []}
                for n, e in c["NetworkSettings"]["Networks"].items()
            }
        }
        endpoint("POST", "/containers/create?name=" + quote(name), body)


def configure(folder, plan, root):
    for _ in range(180):
        from kit import mysql

        try:
            mysql("SELECT 1")
            break
        except subprocess.CalledProcessError:
            time.sleep(1)
    else:
        fail("MySQL did not become ready")
    retained = (
        read(folder / "retained.json") if (folder / "retained.json").exists() else []
    )
    rewrite_db(destinations(plan, root), plan["scope"], retained)
    if (folder / "vectors.json").exists():
        for _ in range(60):
            try:
                rag.request("GET", "collections")
                break
            except OSError:
                time.sleep(1)
        rag.restore(folder)
