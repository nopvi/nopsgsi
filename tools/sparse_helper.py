#!/usr/bin/env python3
"""Read and write Android sparse images."""

from __future__ import annotations

import struct
import sys
from pathlib import Path


BLOCK_SIZE = 4096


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
