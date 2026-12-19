"""Minimal liblp reader used when the host has no lpunpack binary."""

from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

from tools.sparse_helper import unsparse


GEOMETRY_MAGIC = 0x616C4467
HEADER_MAGIC = 0x414C5030
SECTOR = 512
GEOMETRY_FORMAT = "<II32sIII"
HEADER_FORMAT = "<IHHI32sI32s12I"


def _geometry(stream):
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    for offset, reserved in ((0, 0), (4096, 4096), (8192, 4096)):
        if offset + 52 > size:
            continue
        stream.seek(offset)
        values = struct.unpack(GEOMETRY_FORMAT, stream.read(52))
        if values[0] == GEOMETRY_MAGIC:
            return reserved, values
    return None


def _header(stream, offset: int, maximum: int):
    stream.seek(offset)
    first = stream.read(128)
    if len(first) < 128 or struct.unpack("<I", first[:4])[0] != HEADER_MAGIC:
        return None
    header_size = struct.unpack("<I", first[8:12])[0]
    table_size = struct.unpack("<I", first[44:48])[0]
    if not 128 <= header_size <= 4096 or table_size > maximum - header_size:
        return None
    stream.seek(offset)
    header = bytearray(stream.read(header_size))
    checksum = bytes(header[12:44])
    header[12:44] = bytes(32)
    if hashlib.sha256(header).digest() != checksum:
        return None
    tables = stream.read(table_size)
    if hashlib.sha256(tables).digest() != first[48:80]:
        return None
    return first


def _entries(stream, offset: int, count: int, entry_size: int, minimum: int):
    stream.seek(offset)
    data = stream.read(count * entry_size)
    for index in range(count):
        entry = data[index * entry_size : (index + 1) * entry_size]
        if len(entry) >= minimum:
            yield entry[:minimum]


def _read_partitions(stream):
    geometry = _geometry(stream)
    if geometry is None:
        return None
    reserved, (_, _, _, maximum, slots, _) = geometry
    metadata_start = reserved + 2 * 4096
    header_offset = None
    header_data = None
    for slot in range(2 * slots):
        candidate = metadata_start + slot * maximum
        data = _header(stream, candidate, maximum)
        if data is not None:
            header_offset, header_data = candidate, data
            break
    if header_data is None:
        return None
    values = struct.unpack(HEADER_FORMAT, header_data)
    header_size = values[3]
    part_offset, part_count, part_size = values[7:10]
    extent_offset, extent_count, extent_size = values[10:13]
    table_start = header_offset + header_size
    extents = [
        struct.unpack("<QIQI", entry)
        for entry in _entries(
            stream,
            table_start + extent_offset,
            extent_count,
            extent_size,
            24,
        )
    ]
    partitions = {}
    for entry in _entries(
        stream,
        table_start + part_offset,
        part_count,
        part_size,
        52,
    ):
        raw_name, _, first_extent, extent_count, _ = struct.unpack(
            "<36sIIII", entry
        )
        name = raw_name.decode("utf-8", "ignore").rstrip("\0")
        if not name or not all(char.isalnum() or char in "_-" for char in name):
            continue
        partitions[name] = extents[first_extent : first_extent + extent_count]
    return partitions


def _copy_partition(stream, extents, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as output:
        total = 0
        for sectors, target_type, data_sector, source in extents:
            length = sectors * SECTOR
            if target_type == 0:
                if source != 0:
                    raise RuntimeError("unsupported dynamic partition block device")
                stream.seek(data_sector * SECTOR)
                remaining = length
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise RuntimeError("truncated dynamic partition extent")
                    output.write(chunk)
                    remaining -= len(chunk)
            elif target_type == 1:
                output.seek(length, os.SEEK_CUR)
            else:
                raise RuntimeError("unsupported dynamic partition extent type")
            total += length
        output.truncate(total)


def unpack_super(source: str | Path, destination: str | Path) -> list[Path]:
    source_path = Path(source)
    destination_path = Path(destination)
    active = source_path
    temporary = None
    try:
        with source_path.open("rb") as stream:
            sparse = stream.read(4) == b"\x3a\xff\x26\xed"
        if sparse:
            temporary = destination_path / "super.raw.img"
            destination_path.mkdir(parents=True, exist_ok=True)
            unsparse(source_path, temporary)
            active = temporary
        with active.open("rb") as stream:
            partitions = _read_partitions(stream)
            if not partitions:
                raise RuntimeError("no valid dynamic partition metadata found")
            output = []
            for name, extents in partitions.items():
                path = destination_path / f"{name}.img"
                _copy_partition(stream, extents, path)
                if path.stat().st_size:
                    output.append(path)
            return output
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
