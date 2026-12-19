#!/usr/bin/env python3
"""Read and write Android sparse images."""

from __future__ import annotations

import struct
import sys
import os
import shutil
from pathlib import Path


BLOCK_SIZE = 4096
SPARSE_MAGIC = 0xED26FF3A


def unsparse(source: Path, destination: Path) -> None:
    with source.open("rb") as stream:
        header = stream.read(28)
        if len(header) != 28:
            raise RuntimeError("truncated sparse header")
        magic, major, _, file_header, chunk_header, block_size, _, chunks, _ = struct.unpack(
            "<IHHHHIIII", header
        )
        if magic != 0xED26FF3A or major != 1 or block_size == 0:
            raise RuntimeError("invalid sparse header")
        stream.seek(file_header)
        with destination.open("wb") as output:
            for _ in range(chunks):
                chunk = stream.read(chunk_header)
                if len(chunk) < 12:
                    raise RuntimeError("truncated sparse chunk")
                chunk_type, _, blocks, total_size = struct.unpack("<HHII", chunk[:12])
                size = blocks * block_size
                if chunk_type == 0xCAC1:
                    data = stream.read(size)
                    if len(data) != size:
                        raise RuntimeError("truncated raw chunk")
                    output.write(data)
                elif chunk_type == 0xCAC2:
                    fill = stream.read(4)
                    output.write(fill * (size // 4))
                elif chunk_type in {0xCAC3, 0xCAC4}:
                    output.seek(size, 1)
                    if chunk_type == 0xCAC4:
                        stream.read(4)
                else:
                    raise RuntimeError(f"unknown sparse chunk 0x{chunk_type:04x}")
                if total_size < 12:
                    raise RuntimeError("invalid sparse chunk size")


def sparse(source: Path, destination: Path) -> None:
    runs = []
    blocks = (source.stat().st_size + BLOCK_SIZE - 1) // BLOCK_SIZE
    with source.open("rb") as stream:
        for index in range(blocks):
            data = stream.read(BLOCK_SIZE).ljust(BLOCK_SIZE, b"\0")
            kind = "zero" if not any(data) else "raw"
            if runs and runs[-1][0] == kind and runs[-1][1] + runs[-1][2] == index:
                kind, start, count = runs[-1]
                runs[-1] = kind, start, count + 1
            else:
                runs.append((kind, index, 1))
    with destination.open("wb") as output:
        output.write(struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BLOCK_SIZE, blocks, len(runs), 0))
        with source.open("rb") as stream:
            for kind, start, count in runs:
                if kind == "zero":
                    output.write(struct.pack("<HHII", 0xCAC3, 0, count, 12))
                    continue
                stream.seek(start * BLOCK_SIZE)
                data = stream.read(count * BLOCK_SIZE).ljust(count * BLOCK_SIZE, b"\0")
                output.write(struct.pack("<HHII", 0xCAC1, 0, count, 12 + len(data)))
                output.write(data)


def main(mode: str, argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {Path(sys.argv[0]).name} INPUT OUTPUT", file=sys.stderr)
        return 2
    source = Path(argv[0])
    destination = Path(argv[1])
    if mode == "unsparse":
        unsparse(source, destination)
    else:
        sparse(source, destination)
    return 0


def _is_sparse(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return struct.unpack("<I", stream.read(4))[0] == SPARSE_MAGIC
    except (OSError, struct.error):
        return False


def _expand(stream, output, offset: int) -> int:
    start = stream.tell()
    header = stream.read(28)
    if len(header) != 28 or struct.unpack("<I", header[:4])[0] != SPARSE_MAGIC:
        stream.seek(start)
        output.seek(offset)
        shutil.copyfileobj(stream, output, 1024 * 1024)
        return output.tell()
    magic, major, _, file_header, chunk_header, block_size, blocks, chunks, _ = struct.unpack(
        "<IHHHHIIII", header
    )
    if magic != SPARSE_MAGIC or major != 1 or block_size == 0:
        raise RuntimeError("invalid sparse header")
    if file_header > 28:
        stream.seek(file_header - 28, os.SEEK_CUR)
    output.seek(offset)
    written_blocks = 0
    for _ in range(chunks):
        raw_header = stream.read(chunk_header)
        if len(raw_header) < 12:
            raise RuntimeError("truncated sparse chunk header")
        kind, _, count, total_size = struct.unpack("<HHII", raw_header[:12])
        if chunk_header > 12:
            stream.seek(chunk_header - 12, os.SEEK_CUR)
        size = count * block_size
        if total_size < chunk_header:
            raise RuntimeError("invalid sparse chunk size")
        if kind == 0xCAC1:
            data = stream.read(size)
            if len(data) != size:
                raise RuntimeError("truncated sparse raw chunk")
            output.write(data)
        elif kind == 0xCAC2:
            pattern = stream.read(4)
            if len(pattern) != 4:
                raise RuntimeError("truncated sparse fill chunk")
            output.write(pattern * (size // 4))
        elif kind in {0xCAC3, 0xCAC4}:
            output.seek(size, os.SEEK_CUR)
            if kind == 0xCAC4:
                stream.seek(4, os.SEEK_CUR)
        else:
            raise RuntimeError(f"unknown sparse chunk 0x{kind:04x}")
        written_blocks += count
    if written_blocks != blocks:
        raise RuntimeError("sparse block count does not match header")
    return max(output.tell(), offset + blocks * block_size)


def merge_sparse_chunks(paths: list[Path], destination: Path) -> None:
    if not paths:
        raise RuntimeError("no sparse chunks supplied")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".partial")
    end = 0
    try:
        with temporary.open("wb") as output:
            for path in paths:
                with path.open("rb") as stream:
                    end = max(end, _expand(stream, output, 0 if _is_sparse(path) else end))
            output.truncate(end)
        if end == 0:
            raise RuntimeError("sparse chunks produced an empty image")
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
