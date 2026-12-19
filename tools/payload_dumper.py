#!/usr/bin/env python3
"""Extract raw partition images from an Android update payload."""

from __future__ import annotations

import argparse
import bz2
import io
import lzma
import subprocess
import struct
from pathlib import Path

try:
    from tools.bin_helper import get_tool
except ImportError:
    from bin_helper import get_tool


def _varint(data: bytes, position: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while position < len(data):
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, position
        shift += 7
    raise ValueError("invalid protobuf varint")


def _fields(data: bytes):
    position = 0
    while position < len(data):
        key, position = _varint(data, position)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, position = _varint(data, position)
        elif wire == 1:
            value = data[position : position + 8]
            position += 8
        elif wire == 2:
            length, position = _varint(data, position)
            value = data[position : position + length]
            position += length
        elif wire == 5:
            value = data[position : position + 4]
            position += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield number, wire, value


def _values(data: bytes, number: int, wire: int) -> list[object]:
    return [value for field, field_wire, value in _fields(data) if field == number and field_wire == wire]


def _extent(data: bytes) -> tuple[int, int]:
    starts = _values(data, 1, 0)
    blocks = _values(data, 2, 0)
    return int(starts[0]) if starts else 0, int(blocks[0]) if blocks else 0


def _info(data: bytes) -> int:
    sizes = _values(data, 1, 0)
    return int(sizes[0]) if sizes else 0


def _operation_data(data: bytes, operation_type: int) -> bytes:
    if operation_type == 0:
        return data
    if operation_type == 1:
        return bz2.decompress(data)
    if operation_type == 8:
        return lzma.decompress(data)
    if operation_type in {9, 10}:
        tool = get_tool("zstd" if operation_type == 9 else "brotli")
        if not tool:
            raise RuntimeError("payload compression tool is missing")
        result = subprocess.run([tool, "-d", "-c"], input=data, capture_output=True, check=False)
        if result.returncode:
            raise RuntimeError("payload compression failed")
        return result.stdout
    raise RuntimeError(f"payload operation {operation_type} needs the original partition")


def _write_extents(stream, extents: list[tuple[int, int]], data: bytes, block_size: int) -> None:
    position = 0
    for start, blocks in extents:
        length = blocks * block_size
        chunk = data[position : position + length]
        if len(chunk) != length:
            raise RuntimeError("payload operation does not fill its destination extents")
        stream.seek(start * block_size)
        stream.write(chunk)
        position += length


def dump(source: Path, destination: Path) -> list[Path]:
    with source.open("rb") as stream:
        header = stream.read(24)
        if len(header) != 24 or header[:4] != b"CrAU":
            raise RuntimeError(f"invalid payload header: {source}")
        _, _, manifest_size, signature_size = struct.unpack(">4sQQI", header)
        manifest = stream.read(manifest_size)
        stream.seek(signature_size, io.SEEK_CUR)
        data_offset = stream.tell()
        payload = source.read_bytes()
    block_sizes = _values(manifest, 3, 0)
    block_size = int(block_sizes[0]) if block_sizes else 4096
    destination.mkdir(parents=True, exist_ok=True)
    outputs = []
    for partition in _values(manifest, 13, 2):
        names = _values(partition, 1, 2)
        if not names:
            continue
        name = names[0].decode("utf-8", "replace")
        infos = _values(partition, 3, 2)
        size = _info(infos[0]) if infos else 0
        operations = _values(partition, 4, 2)
        parsed = []
        max_end = 0
        for operation in operations:
            kinds = _values(operation, 1, 0)
            offsets = _values(operation, 2, 0)
            lengths = _values(operation, 3, 0)
            extents = [_extent(item) for item in _values(operation, 5, 2)]
            kind = int(kinds[0]) if kinds else 0
            offset = int(offsets[0]) if offsets else 0
            length = int(lengths[0]) if lengths else 0
            max_end = max(max_end, max((start + blocks) * block_size for start, blocks in extents) if extents else 0)
            parsed.append((kind, offset, length, extents))
        size = max(size, max_end)
        output = destination / f"{name}.img"
        with output.open("wb") as stream:
            stream.truncate(size)
            for kind, offset, length, extents in parsed:
                if kind in {6, 7}:
                    continue
                data = payload[data_offset + offset : data_offset + offset + length]
                _write_extents(stream, extents, _operation_data(data, kind), block_size)
        outputs.append(output)
    if not outputs:
        raise RuntimeError("payload has no partition updates")
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dump Android update payload partitions")
    parser.add_argument("input")
    parser.add_argument("-o", "--output", default=".")
    args = parser.parse_args(argv)
    for output in dump(Path(args.input).expanduser().resolve(), Path(args.output).expanduser().resolve()):
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
