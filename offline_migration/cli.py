import subprocess
import sys
from pathlib import Path

import inventory
import rag
import target
from kit import fail, manifest, read, run, write


def main(command, *args):
    if command == "plan":
        project, dest, packages, scope, output, *chunk = args
        plan = inventory.build(
            project, dest, packages, scope, int(chunk[0]) if chunk else 0
        )
        write(output, plan)
        return
    path = Path(args[0])
    if command in ("images", "names"):
        plan = read(path)
        if command == "images":
            snapshots = path.parent / "custom-images.json"
            ids = set(plan["images"].values())
            if snapshots.exists():
                ids.update(read(snapshots).values())
            print("\n".join(sorted(ids)))
        else:
            names = [c["Name"][1:] for c in plan["containers"] if c["State"]["Running"]]
            print("\n".join(sorted(names, key=lambda n: n != "nomad_admin")))
        return
    if command in ("seal", "verify"):
        streamed = {k: v for file in args[1:] for k, v in read(file).items()}
        manifest(path, command == "verify", streamed)
        return
    if command == "write-image-stream":
        from pieces import write_stream

        write(args[2], write_stream(sys.stdin.buffer, path, int(args[1])))
        return
    if command == "read-image-stream":
        from pieces import parts

        subprocess.run(["cat", "--", *parts(path)], check=True)
        return
    if command == "frozen":
        plan = read(path)
        from kit import mysql

        expected = {c["Name"][1:]: c["Id"] for c in plan["containers"]}
        names = set(
            mysql(
                "SELECT service_name FROM services WHERE installed=1 AND is_link_tile=0"
            ).splitlines()
        ) | set(plan["core"])
        actual = inventory.inspect("container", *names)
        if names != set(expected) or any(c["Id"] != expected[c["Name"][1:]] for c in actual):
            fail(
                "Container inventory changed during export. Retry when installation work is finished."
            )
        for c in actual:
            if c["Name"] not in {"/nomad_mysql", "/nomad_redis", "/nomad_qdrant"}:
                if c["State"]["Running"] and not c["State"]["Paused"]:
                    fail(f"Container resumed during quiescence: {c['Name']}")
        return
    if command == "idle":
        # Each BullMQ queue key is specific to its Redis DB. Scheduled update
        # timers are independent of indexing and download work.
        plan = read(path)
        from kit import mysql

        if (
            mysql(
                "SELECT COUNT(*) FROM services WHERE installation_status='installing'"
            )
            != "0"
        ):
            fail("A Supply Depot installation is in progress")
        admin = next(c for c in plan["containers"] if c["Name"] == "/nomad_admin")
        env = dict(s.split("=", 1) for s in admin["Config"]["Env"])

        def redis(*cmd):
            return run(
                "docker",
                "exec",
                "nomad_redis",
                "redis-cli",
                "-n",
                env.get("REDIS_DB", "0"),
                *cmd,
            )

        for key in redis("--scan", "--pattern", "bull:*").splitlines():
            if key.rsplit(":", 1)[-1] in {
                "active",
                "wait",
                "paused",
                "prioritized",
                "waiting-children",
                "delayed",
            }:
                if any(
                    word in key.lower()
                    for word in ("embed", "download", "ingest", "extract")
                ):
                    fail(
                        f"Queue {key} has unfinished work. Complete or resolve it before export."
                    )
        return
    plan = read(path / "plan.json")
    if command == "save-rag":
        rag.save(path, plan)
    elif command == "snapshot-apps":
        snapshots = {}
        log = Path(args[1]) / "temporary-images"
        for name in plan.get("custom", []):
            if run("docker", "diff", name):
                image = run("docker", "commit", name)
                if not image.startswith("sha256:") or len(image) != 71:
                    fail(f"Unexpected committed image ID for {name}")
                with log.open("a") as journal:
                    journal.write(image + "\n")
                snapshots[name] = image
        write(path / "custom-images.json", snapshots)
    elif command == "archive":
        write(args[1], inventory.archive(plan, path))
    elif command == "preflight":
        target.preflight(plan, Path(args[1]), path, args[2:] == ("--prepare-wsl-mount",))
    elif command == "unpack":
        target.unpack(plan, Path(args[1]), path)
    elif command == "apps":
        snapshots = path / "custom-images.json"
        target.create_apps(
            plan, Path(args[1]), read(snapshots) if snapshots.exists() else {}
        )
    elif command == "configure":
        target.configure(path, plan, Path(args[1]))
    elif command == "tag":
        for c in plan["containers"]:
            ref, image = c["Config"]["Image"], inventory.platform_id(c)
            if run("docker", "image", "inspect", "-f", "{{.Id}}", image) != image:
                fail(f"Missing pinned image {image}")
            if not ref.startswith("sha256:") and "@" not in ref:
                run("docker", "image", "tag", image, ref)
    elif command == "start":
        for c in sorted(plan["containers"], key=lambda c: c["Name"] == "/nomad_admin"):
            if c["State"]["Running"]:
                run("docker", "start", c["Name"][1:])
            elif c["Name"] in {"/nomad_mysql", "/nomad_redis", "/nomad_qdrant"}:
                run("docker", "stop", c["Name"][1:])
    else:
        fail(f"Unknown command {command}")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        sys.exit(str(e))
