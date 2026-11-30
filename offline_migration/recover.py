"""Re-run after an interrupted export to resume just the original source services."""

import subprocess
import sys
import time
from pathlib import Path

from kit import run


def recover(journal):
    log = journal / "stopped"
    if not log.exists():
        return
    for name in reversed(log.read_text().splitlines()):
        if run("docker", "inspect", "-f", "{{.State.Paused}}", name) == "true":
            run("docker", "unpause", name)
        if run("docker", "inspect", "-f", "{{.State.Running}}", name) != "true":
            subprocess.run(
                ["docker", "start", name], check=True, stdout=subprocess.DEVNULL
            )
        if name in {"nomad_mysql", "nomad_redis"}:
            for _ in range(90):
                if (
                    run(
                        "docker",
                        "inspect",
                        "-f",
                        "{{if .State.Health}}{{.State.Health.Status}}{{else}}healthy{{end}}",
                        name,
                    )
                    == "healthy"
                ):
                    break
                time.sleep(1)
            else:
                raise RuntimeError(
                    f"{name} did not become healthy. Retry source recovery."
                )
    log.rename(journal / "recovered")


if __name__ == "__main__":
    recover(Path(sys.argv[1]))
