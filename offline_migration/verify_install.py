"""Read-only acceptance probes. Optionally compare with a private source report."""

import argparse
import errno
import json
import sqlite3
import socket
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from inventory import inspect, platform_id
from kit import fail, mysql, read, run, write


def disconnected():
    for family in ("-4", "-6"):
        if json.loads(run("ip", "-j", family, "route", "show", "default")):
            fail(f"Target has an uplink default route ({family})")
    local = []
    for nic in json.loads(run("ip", "-j", "-d", "link", "show")):
        if "UP" not in nic["flags"]:
            continue
        if "LOOPBACK" not in nic["flags"] and nic.get("linkinfo", {}).get(
            "info_kind"
        ) not in {"bridge", "veth"}:
            fail(f"Unexpected active interface on disconnected target: {nic['ifname']}")
        local.append(nic["ifname"])
    for af, ip in [(socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")]:
        with socket.socket(af, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            if sock.connect_ex((ip, 443)) not in {
                errno.ENETUNREACH,
                errno.EHOSTUNREACH,
                errno.EADDRNOTAVAIL,
            }:
                fail(
                    "External address did not fail immediately with an unreachable route"
                )
    print(f"Offline routing checks passed with {len(local)} local interfaces.")


def http(url, body=None, headers=None):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    # Command Center and local app proxies may use fresh self-signed certificates.
    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)
    )
    return opener.open(request, timeout=180)


def address(name, port):
    networks = inspect("container", name)[0]["NetworkSettings"]["Networks"]
    ip = next(iter(networks.values()))["IPAddress"]
    return f"http://{ip}:{port}"


def probe(query, match, chat_model=None):
    admin = address("nomad_admin", 8080)
    with http(admin + "/api/health") as response:
        if json.load(response)["status"] != "ok":
            fail("Command Center health check failed")
    apps = mysql(
        "SELECT service_name FROM services WHERE installed=1 AND is_link_tile=0 ORDER BY service_name"
    ).splitlines()
    containers = inspect("container", *apps)
    images = {
        c["Name"][1:]: (c["Config"].get("Labels") or {}).get(
            "nomad.migration.base-image", platform_id(c)
        )
        for c in containers
    }
    stopped = [c["Name"] for c in containers if not c["State"]["Running"]]
    if stopped:
        fail(f"Installed services are stopped: {stopped}")
    pages = {}
    for name, port, path in [
        ("nomad_filebrowser", 80, "/"),
        ("nomad_calibreweb", 8083, "/"),
        ("nomad_vaultwarden", 80, "/alive"),
    ]:
        if name in apps:
            url = address(name, port)
            if name == "nomad_vaultwarden":
                url = url.replace("http://", "https://", 1)
            with http(url + path) as response:
                if not response.read(1024):
                    fail(f"Empty app response from {name}")
                pages[name] = response.status
    storage = next(
        Path(m["Source"])
        for m in inspect("container", "nomad_admin")[0]["Mounts"]
        if m["Destination"] == "/app/storage"
    )
    rows = mysql(
        "SELECT resource_type,resource_id FROM installed_resources ORDER BY resource_type,resource_id"
    ).splitlines()
    assets = {}
    for directory, pattern in [("zim", "*.zim"), ("maps/pmtiles", "*.pmtiles")]:
        assets[directory] = {
            p.name: p.stat().st_size
            for p in sorted((storage / directory).glob(pattern))
        }
        magic = b"ZIM\x04" if directory == "zim" else b"PMTiles"
        for name in assets[directory]:
            with (storage / directory / name).open("rb") as f:
                if f.read(len(magic)) != magic:
                    fail(f"Invalid content header in {name}")
    if "nomad_kiwix_server" in apps:
        with http(
            address("nomad_kiwix_server", 8080) + "/catalog/v2/entries?count=1"
        ) as response:
            feed = ET.fromstring(response.read())
            links = [
                link.get("href")
                for link in feed.findall(".//{*}entry/{*}link")
                if link.get("type") == "text/html"
            ]
        if assets["zim"]:
            if not links or not links[0].startswith("/content/"):
                fail("Kiwix catalog has no readable book")
            with http(address("nomad_kiwix_server", 8080) + links[0] + "/") as article:
                if not article.read(4096):
                    fail("Empty Kiwix book landing page")
    if assets["maps/pmtiles"]:
        name = next(iter(assets["maps/pmtiles"]))
        with http(
            admin + "/pmtiles/" + name, headers={"Range": "bytes=0-7"}
        ) as response:
            if response.status != 206 or response.read(8)[:7] != b"PMTiles":
                fail("Map range request failed")
    databases = {}
    for name in [
        "vaultwarden/db.sqlite3",
        "homebox/homebox.db",
        "calibreweb/config/app.db",
        "books/metadata.db",
    ]:
        p = storage / name
        if p.is_file():
            con = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
            try:
                if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    fail(f"Failed SQLite quick_check for {name}")
                databases[name] = con.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table'"
                ).fetchone()[0]
            finally:
                con.close()
    report = dict(images=images, resources=rows, assets=assets, sqlite_tables=databases)
    project = inspect("container", "nomad_admin")[0]["Config"]["Labels"][
        "com.docker.compose.project"
    ]
    core_ids = run(
        "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + project
    ).split()
    core = inspect("container", *core_ids)
    report["management_images"] = {c["Name"][1:]: platform_id(c) for c in core}
    if any(row == "dataset\topenfda-drug-labels" for row in rows):
        report["drug_labels"] = int(mysql("SELECT COUNT(*) FROM drug_labels"))
        if report["drug_labels"] == 0:
            fail("Installed drug reference has no label records")
    if "calibreweb/config/app.db" in databases:
        app_db = storage / "calibreweb/config/app.db"
        with sqlite3.connect(app_db.as_uri() + "?mode=ro", uri=True) as conn:
            report["calibre_library"] = conn.execute(
                "SELECT config_calibre_dir FROM settings"
            ).fetchone()[0]
    report["app_http"] = pages
    if "nomad_ollama" in apps:
        ollama = address("nomad_ollama", 11434)
        with http(ollama + "/api/tags") as res:
            report["models"] = {
                m["name"]: m["digest"] for m in json.load(res)["models"]
            }
    if query:
        with http(
            ollama + "/api/embed",
            {"model": "nomic-embed-text:v1.5", "input": "search_query: " + query},
        ) as res:
            vector = json.load(res)["embeddings"][0]
        qdrant = address("nomad_qdrant", 6333)
        collection = qdrant + "/collections/nomad_knowledge_base"
        with http(
            collection + "/points/search",
            {"vector": vector, "limit": 3, "with_payload": True},
        ) as res:
            points = json.load(res)["result"]
        hits = [
            p["id"]
            for p in points
            if match in json.dumps(p["payload"], ensure_ascii=False)
        ]
        if not hits:
            fail("The expected passage was absent from the top three retrieved points")
        if chat_model:
            with http(
                admin + "/api/ollama/chat",
                {
                    "model": chat_model,
                    "stream": False,
                    "messages": [{"role": "user", "content": query}],
                },
            ) as response:
                chat = json.load(response)
            expected_sources = {
                p["payload"]["source"] for p in points if p["id"] in hits
            }
            citations = {s["source"] for s in chat.get("sources", [])}
            if (
                not expected_sources & citations
                or match.lower() not in chat["message"]["content"].lower()
            ):
                fail(
                    "Command Center chat did not answer with the requested passage and citation"
                )
            report["chat_sources"] = sorted(expected_sources & citations)
        with http(collection + "/points/count", {"exact": True}) as res:
            report["vectors"] = json.load(res)["result"]["count"]
        report["matching_ids"] = hits
        report["indexed"] = mysql(
            "SELECT HEX(file_path),chunks_embedded FROM kb_ingest_state WHERE state='indexed' ORDER BY file_path"
        ).splitlines()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query")
    parser.add_argument("--require-disconnected", action="store_true")
    parser.add_argument("--match")
    parser.add_argument(
        "--chat-model", help="exercise Command Center chat and require a citation"
    )
    parser.add_argument("--write", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if args.require_disconnected:
        disconnected()
    if bool(args.query) != bool(args.match) or (args.chat_model and not args.query):
        parser.error("Supply both --query and --match")
    result = probe(args.query, args.match, args.chat_model)
    if args.compare:
        expected = read(args.compare)
        for key in set(result) | set(expected):
            if result.get(key) != expected.get(key):
                fail(f"Source and target differ in {key}")
    if args.write:
        write(args.write, result)
    print(
        f"Verified {len(result['images'])} app images, {len(result['resources'])} resource rows, "
        f"{len(result['sqlite_tables'])} SQLite databases and {result.get('vectors', 0)} queried collection points."
    )
