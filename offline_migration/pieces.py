"""Expose split media files as a seekable stream for tar verification."""

import bisect
import hashlib
import os
import subprocess


def parts(path):
    found = sorted(path.parent.glob(path.name + ".part-*"))
    if path.is_file() and not found:
        return [path]
    if not found or path.exists():
        raise ValueError(f"Missing or ambiguous archive {path}")
    for i, p in enumerate(found):
        if p.name != f"{path.name}.part-{i:06d}" or not p.stat().st_size:
            raise ValueError(f"Missing or empty archive part in {path}")
    return found


class Reader:
    def __init__(self, path):
        self.parts = parts(path)
        self.ends = []
        end = 0
        for part in self.parts:
            end += part.stat().st_size
            self.ends.append(end)
        self.size, self.pos = end, 0
        self.open_index, self.file = None, None

    def tell(self):
        return self.pos

    def seek(self, offset, whence=os.SEEK_SET):
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.pos, os.SEEK_END: self.size}[whence]
        self.pos = base + offset
        if self.pos < 0:
            raise ValueError("Negative archive offset")
        return self.pos

    def read(self, n=-1):
        remain = self.size - self.pos if n < 0 else min(n, self.size - self.pos)
        chunks = []
        while remain > 0:
            i = bisect.bisect_right(self.ends, self.pos)
            if self.open_index != i:
                self.close()
                self.file = self.parts[i].open("rb")
                self.open_index = i
            self.file.seek(self.pos - (self.ends[i - 1] if i else 0))
            data = self.file.read(min(remain, self.ends[i] - self.pos))
            if not data:
                raise ValueError("Archive truncated during read")
            chunks.append(data)
            remain -= len(data)
            self.pos += len(data)
        return b"".join(chunks)

    def close(self):
        if self.file:
            self.file.close()
        self.file, self.open_index = None, None


def write_stream(stream, path, chunk):
    """Hash the bytes being sent to media. Verification rereads them on the target."""
    result = {}
    block = stream.read(min(chunk or 4194304, 4194304))
    while block:
        part = path.with_name(f"{path.name}.part-{len(result):06}") if chunk else path
        h = hashlib.sha256()
        count = 0
        with part.open("xb") as out:
            while block:
                out.write(block)
                h.update(block)
                count += len(block)
                if chunk and count == chunk:
                    block = stream.read(min(chunk, 4194304))
                    break
                block = stream.read(min(chunk - count, 4194304) if chunk else 4194304)
            out.flush()
            os.fsync(out.fileno())
        result[part.name] = [count, h.hexdigest()]
    if not result:
        raise ValueError(f"Empty input while writing {path}")
    return result


def save(command, path, chunk):
    with subprocess.Popen(command, stdout=subprocess.PIPE) as producer:
        try:
            hashes = write_stream(producer.stdout, path, chunk)
        finally:
            producer.stdout.close()
        if producer.wait():
            raise ValueError(f"Writing {path} failed")
    return hashes


def feed(command, path):
    with subprocess.Popen(
        ["cat", "--", *parts(path)], stdout=subprocess.PIPE
    ) as producer:
        try:
            subprocess.run(command, stdin=producer.stdout, check=True)
        finally:
            producer.stdout.close()
        if producer.wait() not in (0, -13):
            raise ValueError(f"Reading {path} failed")
