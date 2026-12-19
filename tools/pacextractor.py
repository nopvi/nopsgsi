#!/usr/bin/env python3
"""Extract image entries from a Spreadtrum PAC container."""

from __future__ import annotations

import argparse
import re
import struct
from pathlib import Path


def _entries(data: bytes) -> list[tuple[str, int, int]]:
    starts = []
    counts = []
    for offset in (8, 12, 16):
        if offset + 4 <= len(data):
            value = struct.unpack_from("<I", data, offset)[0]
            if 0x20 <= value <= 0x10000:
                starts.append(value)
    for offset in (12, 16, 20):
        if offset + 4 <= len(data):
            value = struct.unpack_from("<I", data, offset)[0]
            if 0 < value < 4096:
                counts.append(value)
    starts.extend((0x40, 0x80, 0x100))
    for start in starts:
        for count in counts + [256]:
            for width in (0x50, 0x58, 0x60, 0x100):
                found = []
                for index in range(count):
                    position = start + index * width
                    if position + width > len(data):
                        break
                    raw_name = data[position : position + min(0x40, width)].split(b"\0", 1)[0]
                    try:
                        name = raw_name.decode("ascii")
                    except UnicodeDecodeError:
                        continue
                    if not name or not re.fullmatch(r"[A-Za-z0-9_.+@-]+", name):
                        continue
                    for offset in (0x40, 0x44, 0x48, 0x4C, 0x50, 0x54):
                        if offset + 8 > width:
                            continue
                        item_offset, item_size = struct.unpack_from("<II", data, position + offset)
                        if item_size and item_offset < len(data) and item_size <= len(data) - item_offset:
                            found.append((name, item_offset, item_size))
                            break
                if len(found) >= 2:
                    return list(dict.fromkeys(found))
    return []


def extract(source: Path, destination: Path) -> list[Path]:
    data = source.read_bytes()
    destination.mkdir(parents=True, exist_ok=True)
    entries = _entries(data)
    outputs = []
    if entries:
        for name, offset, size in entries:
            safe_name = re.sub(r"[^A-Za-z0-9._+-]+", "_", name) or "partition.img"
            output = destination / safe_name
            output.write_bytes(data[offset : offset + size])
            outputs.append(output)
        return outputs
    for marker in (b"ANDROID!", b"\x3a\xff\x26\xed"):
        offset = data.find(marker)
        if offset >= 0:
            output = destination / f"pac_{offset:x}.img"
            output.write_bytes(data[offset:])
            outputs.append(output)
    if not outputs:
        raise RuntimeError(f"no PAC entries found in {source}")
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract PAC image entries")
    parser.add_argument("input")
    parser.add_argument("output_pos", nargs="?")
    parser.add_argument("-o", "--output", dest="output")
    args = parser.parse_args(argv)
    source = Path(args.input).expanduser().resolve()
    destination = Path(args.output or args.output_pos or source.with_suffix("")).expanduser().resolve()
    for output in extract(source, destination):
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
