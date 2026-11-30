"""Transfer existing vectors without issuing an embedding request."""

import json
import urllib.request
from functools import cache
from pathlib import Path

from kit import fail, mysql, read, run, write
from pieces import parts

COLLECTION = "nomad_knowledge_base"


@cache
def address():
    networks = json.loads(
        run(
            "docker",
            "inspect",
            "-f",
            "{{json .NetworkSettings.Networks}}",
            "nomad_qdrant",
        )
    )
    return next(iter(networks.values()))["IPAddress"]


def request(method, path, body=None):
    req = urllib.request.Request(
        f"http://{address()}:6333/{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        req, timeout=120
    ) as res:
        return json.load(res)["result"]


def approved(source, tag, ids):
    filename = Path(source).name
    return tag.lower() in {"medical", "medicine", "health", "survival", "personal"} or (
        "kb_uploads" in Path(source).parts
        or any(filename.startswith(i + "_") for i in ids)
    )


def select_sources():
    result = set()
    spec = read(
        Path(__file__).resolve().parent.parent / "collections" / "kiwix-categories.json"
    )
    ids = {
        r["id"]
        for cat in spec["categories"]
        if cat["slug"] in {"medicine", "survival"}
        for tier in cat["tiers"]
        for r in tier["resources"]
    }
    for row in mysql(
        "SELECT HEX(file_path),HEX(COALESCE(collection,'')),state FROM kb_ingest_state"
    ).splitlines():
        src, tag, state = row.split("\t")
        source = bytes.fromhex(src).decode()
        if state == "indexed" and approved(source, bytes.fromhex(tag).decode(), ids):
            result.add(source)
    return sorted(result)


def selected():
    sources = select_sources()
    names = {x["name"] for x in request("GET", "collections")["collections"]}
    if names - {COLLECTION}:
        fail("Custom Qdrant collections present. Use --rag-scope all.")
    retained = set()
    if COLLECTION in names:
        for source in sources:
            body = {
                "filter": {"must": [{"key": "source", "match": {"value": source}}]},
                "limit": 128,
                "with_vector": True,
                "with_payload": True,
            }
            while True:
                page = request("POST", f"collections/{COLLECTION}/points/scroll", body)
                for point in page["points"]:
                    retained.add(source)
                    record = {k: point[k] for k in ("id", "vector", "payload")}
                    yield source, (json.dumps(record) + "\n").encode()
                if page["next_page_offset"] is None:
                    break
                body["offset"] = page["next_page_offset"]
    if retained != set(sources):
        fail(
            "An indexed curated source has no matching vectors. Repair the source before retrying."
        )


def save(folder, plan):
    if plan["scope"] != "curated-only" or not plan["rag"]:
        return
    names = {c["name"] for c in request("GET", "collections")["collections"]}
    if COLLECTION in names:
        info = request("GET", f"collections/{COLLECTION}")
        write(folder / "vectors.json", info["config"]["params"]["vectors"])
    retained = set()
    number, written, out = 0, 0, None
    try:
        for source, line in selected():
            if plan["chunk"] and len(line) > plan["chunk"]:
                fail("A single vector record exceeds the selected chunk size")
            if out is None or (plan["chunk"] and written + len(line) > plan["chunk"]):
                if out:
                    out.close()
                suffix = f".part-{number:06}" if plan["chunk"] else ""
                out = (folder / ("points.jsonl" + suffix)).open("xb")
                number += 1
                written = 0
            out.write(line)
            written += len(line)
            retained.add(source)
    finally:
        if out:
            out.close()
    if not retained:
        (folder / "points.jsonl").touch(exist_ok=False)
    write(folder / "retained.json", sorted(retained))


def restore(folder):
    if not (folder / "vectors.json").exists():
        return
    request(
        "PUT", f"collections/{COLLECTION}", {"vectors": read(folder / "vectors.json")}
    )
    batch, total = [], 0

    def upload():
        request("PUT", f"collections/{COLLECTION}/points?wait=true", {"points": batch})
        batch.clear()

    for part in parts(folder / "points.jsonl"):
        with part.open() as stream:
            for line in stream:
                batch.append(json.loads(line))
                total += 1
                if len(batch) == 128:
                    upload()
    if batch:
        upload()
    count = request("POST", f"collections/{COLLECTION}/points/count", {"exact": True})[
        "count"
    ]
    if count != total:
        fail(f"Expected {total} restored vectors, got {count}")
