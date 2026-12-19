"""Unpack firmware containers and Android partition images."""

from __future__ import annotations

import bz2
import binascii
import hashlib
import io
import lzma
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from tools.bin_helper import get_tool
from tools.sparse_helper import merge_sparse_chunks
from modules.delta import DeltaError, apply_bsdiff


class ExtractionError(RuntimeError):
    pass


@dataclass
class ExtractionResult:
    root: Path
    partitions: dict[str, Path] = field(default_factory=dict)
    raw_images: dict[str, Path] = field(default_factory=dict)
    source: Path | None = None


def _run(command: list[str], *, input_data: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, input=input_data, capture_output=True, check=False)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, b"", str(exc).encode())


def _require(tool: str) -> str:
    path = get_tool(tool)
    if not path:
        raise ExtractionError(f"required command is missing: {tool}")
    return path


def _magic(path: Path, size: int = 8) -> bytes:
    try:
        with path.open("rb") as stream:
            return stream.read(size)
    except OSError:
        return b""


def _safe_member_path(root: Path, member: str) -> Path:
    target = (root / member).resolve()
    if target != root.resolve() and root.resolve() not in target.parents:
        raise ExtractionError(f"archive member escapes extraction directory: {member}")
    return target


def _safe_extract_zip(path: Path, destination: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            target = _safe_member_path(destination, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)


def _safe_extract_tar(path: Path, destination: Path) -> None:
    with tarfile.open(path, "r:*") as archive:
        for member in archive.getmembers():
            target = _safe_member_path(destination, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.issym() or member.islnk():
                target.parent.mkdir(parents=True, exist_ok=True)
                link = member.linkname
                if target.exists() or target.is_symlink():
                    target.unlink()
                target.symlink_to(link)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is not None:
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output, 1024 * 1024)
                    try:
                        os.chmod(target, member.mode & 0o7777)
                    except OSError:
                        pass


def _is_sparse(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(4) == b"\x3a\xff\x26\xed"
    except OSError:
        return False


def _is_ext4(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            stream.seek(0x438)
            return stream.read(2) == b"\x53\xef"
    except OSError:
        return False


def _is_erofs(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            stream.seek(1024)
            return stream.read(4) == b"\xe2\xe1\xf5\xe0"
    except OSError:
        return False


def _unsparse_native(source: Path, destination: Path) -> None:
    with source.open("rb") as stream:
        header = stream.read(28)
        if len(header) != 28:
            raise ExtractionError(f"invalid sparse image: {source}")
        magic, major, minor, file_header, chunk_header, block_size, total_blocks, total_chunks, _ = struct.unpack(
            "<IHHHHIIII", header
        )
        if magic != 0xED26FF3A or major != 1 or file_header < 28 or chunk_header < 12:
            raise ExtractionError(f"unsupported sparse image header: {source}")
        if file_header > 28:
            stream.seek(file_header - 28, io.SEEK_CUR)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as output:
            for _ in range(total_chunks):
                chunk = stream.read(chunk_header)
                if len(chunk) < 12:
                    raise ExtractionError(f"truncated sparse image: {source}")
                chunk_type, _, chunk_blocks, total_size = struct.unpack("<HHII", chunk[:12])
                size = chunk_blocks * block_size
                if chunk_type == 0xCAC1:
                    data = stream.read(size)
                    if len(data) != size:
                        raise ExtractionError(f"truncated raw sparse chunk: {source}")
                    output.write(data)
                elif chunk_type == 0xCAC2:
                    fill = stream.read(4)
                    if len(fill) != 4:
                        raise ExtractionError(f"truncated fill sparse chunk: {source}")
                    output.write(fill * (size // 4))
                elif chunk_type in {0xCAC3, 0xCAC4}:
                    output.seek(size, io.SEEK_CUR)
                    if chunk_type == 0xCAC4:
                        stream.read(4)
                else:
                    raise ExtractionError(f"unknown sparse chunk type 0x{chunk_type:04x}")
                if total_size < chunk_header:
                    raise ExtractionError(f"invalid sparse chunk size in {source}")


def _raw_image(path: Path, work_dir: Path) -> Path:
    if not _is_sparse(path):
        return path
    destination = work_dir / f"{path.stem}.raw.img"
    simg2img = get_tool("simg2img")
    if simg2img:
        result = _run([simg2img, str(path), str(destination)])
        if result.returncode == 0 and destination.exists():
            return destination
    _unsparse_native(path, destination)
    return destination


def _partition_name(path: Path) -> str:
    name = path.name
    for suffix in (".new.dat.br", ".new.dat", ".transfer.list", ".img", ".bin"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name.removesuffix(".tar").removesuffix(".md5") or "system"


def _extract_ext4(path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    debugfs = _require("debugfs")
    result = _run([debugfs, "-R", f"rdump / {destination}", str(path)])
    if result.returncode:
        raise ExtractionError(
            f"debugfs could not extract {path}: {result.stderr.decode('utf-8', 'replace').strip()}"
        )


def _extract_erofs(path: Path, destination: Path) -> None:
    fsck_erofs = _require("fsck.erofs")
    destination.mkdir(parents=True, exist_ok=True)
    result = _run([fsck_erofs, f"--extract={destination}", str(path)])
    if result.returncode:
        raise ExtractionError(
            f"fsck.erofs could not extract {path}: {result.stderr.decode('utf-8', 'replace').strip()}"
        )


def _extract_partition(path: Path, partitions_dir: Path, scratch: Path) -> Path:
    name = _partition_name(path)
    destination = partitions_dir / name
    if destination.exists():
        shutil.rmtree(destination)
    image = _raw_image(path, scratch)
    if _is_ext4(image):
        _extract_ext4(image, destination)
    elif _is_erofs(image):
        _extract_erofs(image, destination)
    else:
        raise ExtractionError(f"unsupported partition image format: {path}")
    return destination


def _parse_pac_entries(data: bytes) -> list[tuple[str, int, int]]:
    header_sizes = []
    for offset in (8, 12, 16):
        if offset + 4 <= len(data):
            value = struct.unpack_from("<I", data, offset)[0]
            if 0x20 <= value <= 0x10000:
                header_sizes.append(value)
    header_sizes.extend([0x40, 0x80, 0x100])
    counts = []
    for offset in (12, 16, 20):
        if offset + 4 <= len(data):
            value = struct.unpack_from("<I", data, offset)[0]
            if 0 < value < 4096:
                counts.append(value)
    entries: list[tuple[str, int, int]] = []
    seen: set[tuple[int, int]] = set()
    for start in header_sizes:
        if start >= len(data):
            continue
        for count in counts + [256]:
            for width in (0x50, 0x58, 0x60, 0x100):
                if start + width > len(data):
                    continue
                found: list[tuple[str, int, int]] = []
                for index in range(count):
                    position = start + index * width
                    if position + width > len(data):
                        break
                    raw_name = data[position : position + min(0x40, width)]
                    raw_name = raw_name.split(b"\0", 1)[0]
                    try:
                        name = raw_name.decode("ascii")
                    except UnicodeDecodeError:
                        continue
                    if not name or not re.fullmatch(r"[A-Za-z0-9_.+@-]+", name):
                        continue
                    candidates = []
                    for offset in (0x40, 0x44, 0x48, 0x4C, 0x50, 0x54):
                        if offset + 8 <= width:
                            small_offset, small_size = struct.unpack_from("<II", data, position + offset)
                            candidates.append((small_offset, small_size))
                        if offset + 16 <= width:
                            large_offset, large_size = struct.unpack_from("<QQ", data, position + offset)
                            candidates.append((large_offset, large_size))
                    for item_offset, item_size in candidates:
                        if item_size and item_offset < len(data) and item_size <= len(data) - item_offset:
                            found.append((name, item_offset, item_size))
                            break
                if len(found) >= 2:
                    for item in found:
                        key = (item[1], item[2])
                        if key not in seen:
                            seen.add(key)
                            entries.append(item)
                    if entries:
                        return entries
    return entries


def _extract_pac(path: Path, destination: Path) -> list[Path]:
    pacextractor = get_tool("pacextractor")
    if pacextractor:
        destination.mkdir(parents=True, exist_ok=True)
        before = set(destination.glob("*"))
        result = _run([pacextractor, str(path), str(destination)])
        outputs = [item for item in destination.glob("*") if item not in before and item.is_file()]
        if result.returncode == 0 and outputs:
            return outputs
    data = path.read_bytes()
    entries = _parse_pac_entries(data)
    output: list[Path] = []
    if not entries:
        for match in re.finditer(b"(?:ANDROID!|\x3a\xff\x26\xed)", data):
            start = match.start()
            name = destination / f"pac_{start:x}.img"
            name.parent.mkdir(parents=True, exist_ok=True)
            name.write_bytes(data[start:])
            output.append(name)
        if not output:
            raise ExtractionError(f"could not locate PAC payload entries in {path}")
        return output
    destination.mkdir(parents=True, exist_ok=True)
    for name, start, size in entries:
        output_path = destination / _safe_filename(name)
        output_path.write_bytes(data[start : start + size])
        output.append(output_path)
    return output


def _safe_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._+-]+", "_", value)
    return value or "partition.img"


def _fields(data: bytes):
    position = 0
    while position < len(data):
        key, position = _varint(data, position)
        number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, position = _varint(data, position)
        elif wire_type == 1:
            value = data[position : position + 8]
            position += 8
        elif wire_type == 2:
            length, position = _varint(data, position)
            value = data[position : position + length]
            position += length
        elif wire_type == 5:
            value = data[position : position + 4]
            position += 4
        else:
            break
        yield number, wire_type, value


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
        if shift > 63:
            break
    raise ExtractionError("invalid protobuf varint in payload.bin")


def _field_values(data: bytes, number: int, wire_type: int | None = None) -> list[object]:
    return [value for field, wire, value in _fields(data) if field == number and (wire_type is None or wire == wire_type)]


def _parse_extent(data: bytes) -> tuple[int, int]:
    start = _field_values(data, 1, 0)
    blocks = _field_values(data, 2, 0)
    return int(start[0]) if start else 0, int(blocks[0]) if blocks else 0


def _parse_info(data: bytes) -> tuple[int, list[tuple[int, int]]]:
    sizes = _field_values(data, 1, 0)
    extents = [_parse_extent(value) for value in _field_values(data, 3, 2)]
    return (int(sizes[0]) if sizes else 0), extents


def _decompress_replace(data: bytes) -> bytes:
    if data.startswith(b"BZh"):
        return bz2.decompress(data)
    if data.startswith(b"\xfd7zXZ\x00"):
        return lzma.decompress(data)
    if data.startswith(b"\x28\xb5\x2f\xfd"):
        tool_path = _require("zstd")
        result = _run([tool_path, "-d", "-c"], input_data=data)
        if result.returncode:
            raise ExtractionError("zstd could not decompress a payload operation")
        return result.stdout
    return data


def _decompress_operation(data: bytes, operation_type: int) -> bytes:
    if operation_type == 0:
        return _decompress_replace(data)
    if operation_type == 1:
        return bz2.decompress(data)
    if operation_type == 8:
        return lzma.decompress(data)
    if operation_type == 14:
        tool_path = _require("zstd")
        result = _run([tool_path, "-d", "-c"], input_data=data)
        if result.returncode:
            raise ExtractionError("zstd could not decompress a payload operation")
        return result.stdout
    if operation_type in {3, 5, 9, 10}:
        raise ExtractionError(f"payload operation type {operation_type} needs source data")
    raise ExtractionError(f"unsupported payload operation type {operation_type}")


def _write_extents(stream, extents: list[tuple[int, int]], data: bytes, block_size: int) -> None:
    position = 0
    for start, blocks in extents:
        length = blocks * block_size
        chunk = data[position : position + length]
        if len(chunk) < length:
            raise ExtractionError("payload operation is shorter than its destination extents")
        stream.seek(start * block_size)
        stream.write(chunk)
        position += length


def _extent_list(data: bytes, field: int) -> list[tuple[int, int]]:
    return [_parse_extent(item) for item in _field_values(data, field, 2)]


def _extent_size(extents: list[tuple[int, int]], block_size: int) -> int:
    return sum(blocks for _, blocks in extents) * block_size


def _read_extents(
    source: Path,
    extents: list[tuple[int, int]],
    block_size: int,
    limit: int | None = None,
) -> bytes:
    maximum = limit if limit is not None else source.stat().st_size
    result = bytearray()
    with source.open("rb") as stream:
        for start, blocks in extents:
            offset = start * block_size
            length = blocks * block_size
            if offset < 0 or offset + length > maximum:
                raise ExtractionError(f"source extent exceeds the previous partition: {source}")
            stream.seek(offset)
            chunk = stream.read(length)
            if len(chunk) != length:
                raise ExtractionError(f"source extent is truncated: {source}")
            result.extend(chunk)
    return bytes(result)


def _partition_info(data: bytes) -> tuple[int, bytes | None]:
    sizes = _field_values(data, 1, 0)
    hashes = _field_values(data, 2, 2)
    return (int(sizes[0]) if sizes else 0, bytes(hashes[0]) if hashes else None)


def _sha256_prefix(path: Path, size: int | None = None) -> bytes:
    digest = hashlib.sha256()
    remaining = size
    with path.open("rb") as stream:
        while remaining is None or remaining:
            chunk_size = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest.digest()


def _extract_payload(
    path: Path,
    partitions_dir: Path,
    source_images: dict[str, Path] | None = None,
) -> list[Path]:
    payload_dumper = get_tool("payload-dumper-go")
    if payload_dumper and Path(payload_dumper).name != "payload_dumper.py":
        partitions_dir.mkdir(parents=True, exist_ok=True)
        before = set(partitions_dir.glob("*.img"))
        result = _run([payload_dumper, "-o", str(partitions_dir), str(path)])
        outputs = [item for item in partitions_dir.glob("*.img") if item not in before and item.is_file()]
        if result.returncode == 0 and outputs:
            return outputs
    with path.open("rb") as stream:
        header = stream.read(24)
        if len(header) != 24 or header[:4] != b"CrAU":
            raise ExtractionError(f"invalid payload.bin header: {path}")
        _, version, manifest_size, metadata_signature_size = struct.unpack(">4sQQI", header)
        manifest = stream.read(manifest_size)
        stream.seek(metadata_signature_size, io.SEEK_CUR)
        data_offset = stream.tell()
        payload = path.read_bytes()
    block_size_values = []
    partitions = []
    for field, wire, value in _fields(manifest):
        if field == 3 and wire == 0:
            block_size_values.append(int(value))
        if field == 13 and wire == 2:
            partitions.append(value)
    block_size = block_size_values[0] if block_size_values else 4096
    output: list[Path] = []
    source_images = source_images or {}
    for partition in partitions:
        names = _field_values(partition, 1, 2)
        if not names:
            continue
        name = names[0].decode("utf-8", "replace")
        old_info_values = _field_values(partition, 6, 2)
        new_info_values = _field_values(partition, 7, 2)
        old_size, old_hash = _partition_info(old_info_values[0]) if old_info_values else (0, None)
        size, new_hash = _partition_info(new_info_values[0]) if new_info_values else (0, None)
        operations = _field_values(partition, 8, 2)
        source = (
            source_images.get(name)
            or source_images.get(f"{name}.img")
            or source_images.get(f"{name}_a")
            or source_images.get(f"{name}_a.img")
            or source_images.get(f"{name}_b")
            or source_images.get(f"{name}_b.img")
        )
        if source is not None and old_size:
            source = Path(source)
            if not source.is_file():
                raise ExtractionError(f"previous partition does not exist: {source}")
            if old_hash:
                digest = _sha256_prefix(source, old_size)
                if digest != old_hash:
                    raise ExtractionError(f"previous partition SHA-256 mismatch: {name}")
        parsed_operations = []
        max_end = 0
        for operation in operations:
            types = _field_values(operation, 1, 0)
            offsets = _field_values(operation, 2, 0)
            lengths = _field_values(operation, 3, 0)
            sources = _extent_list(operation, 4)
            destinations = _extent_list(operation, 6)
            operation_type = int(types[0]) if types else 0
            data_start = int(offsets[0]) if offsets else 0
            data_length = int(lengths[0]) if lengths else 0
            for start, blocks in destinations:
                max_end = max(max_end, (start + blocks) * block_size)
            parsed_operations.append((operation_type, data_start, data_length, sources, destinations, operation))
        size = max(size, max_end)
        destination = partitions_dir / f"{_safe_filename(name)}.img"
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".partial")
        try:
            with temporary.open("wb") as output_file:
                output_file.truncate(size)
                for operation_type, data_start, data_length, sources, destinations, operation in parsed_operations:
                    destination_size = _extent_size(destinations, block_size)
                    operation_data = payload[data_offset + data_start : data_offset + data_start + data_length]
                    data_hash = _field_values(operation, 8, 2)
                    if data_hash and hashlib.sha256(operation_data).digest() != data_hash[0]:
                        raise ExtractionError(f"payload operation SHA-256 mismatch: {name}")
                    if operation_type in {6, 7}:
                        continue
                    if operation_type in {0, 1, 8, 14}:
                        unpacked = _decompress_operation(operation_data, operation_type)
                    elif operation_type in {2, 4}:
                        if source is None:
                            raise ExtractionError(f"payload operation needs the previous partition: {name}")
                        unpacked = _read_extents(source, sources, block_size, old_size or None)
                    elif operation_type in {3, 5, 9, 10}:
                        if source is None:
                            raise ExtractionError(f"payload delta needs the previous partition: {name}")
                        source_data = _read_extents(source, sources, block_size, old_size or None)
                        source_hash = _field_values(operation, 9, 2)
                        if source_hash and hashlib.sha256(source_data).digest() != source_hash[0]:
                            raise ExtractionError(f"payload source SHA-256 mismatch: {name}")
                        try:
                            unpacked = apply_bsdiff(source_data, operation_data, destination_size)
                        except DeltaError as exc:
                            raise ExtractionError(str(exc)) from exc
                    else:
                        raise ExtractionError(f"unsupported payload operation type {operation_type}")
                    if len(unpacked) > destination_size:
                        raise ExtractionError(f"payload operation exceeds destination extents: {name}")
                    unpacked = unpacked.ljust(destination_size, b"\0")
                    _write_extents(output_file, destinations, unpacked, block_size)
            if new_hash and _sha256_prefix(temporary, size) != new_hash:
                raise ExtractionError(f"new partition SHA-256 mismatch: {name}")
            temporary.replace(destination)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        output.append(destination)
    if not output:
        raise ExtractionError(f"payload.bin contains no partition updates: {path}")
    return output


def _ranges(value: str) -> list[tuple[int, int]]:
    result = []
    for item in value.split(","):
        if not item:
            continue
        start, end = item.split("-", 1)
        result.append((int(start), int(end)))
    return result


def _brotli_file(source: Path, destination: Path) -> None:
    brotli = get_tool("brotli")
    if brotli:
        result = _run([brotli, "-d", "-c", str(source)])
        if result.returncode == 0:
            destination.write_bytes(result.stdout)
            return
    raise ExtractionError("brotli is required for .new.dat.br files")


def _extract_new_dat(data_path: Path, transfer_path: Path, partitions_dir: Path) -> Path:
    lines = transfer_path.read_text(errors="replace").splitlines()
    if len(lines) < 2:
        raise ExtractionError(f"invalid transfer list: {transfer_path}")
    total_blocks = int(lines[1].strip())
    destination = partitions_dir / f"{_safe_filename(_partition_name(data_path))}.img"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with data_path.open("rb") as data, destination.open("wb") as output:
        output.truncate(total_blocks * 4096)
        for line in lines[4:]:
            if not line:
                continue
            operation, _, ranges = line.partition(" ")
            if operation not in {"new", "zero", "erase"}:
                continue
            blocks = _ranges(ranges)
            if operation == "new":
                for start, end in blocks:
                    length = (end - start) * 4096
                    chunk = data.read(length)
                    if len(chunk) != length:
                        raise ExtractionError(f"new.dat is shorter than transfer list: {data_path}")
                    output.seek(start * 4096)
                    output.write(chunk)
    return destination


def _strip_md5_tar(path: Path, scratch: Path) -> Path:
    if not path.name.lower().endswith(".tar.md5"):
        return path
    data = path.read_bytes()
    while data and data[-1] in b"\r\n \t":
        data = data[:-1]
    match = re.search(rb"[0-9a-fA-F]{32}$", data)
    if match:
        data = data[: match.start()]
    destination = scratch / path.name[:-4]
    destination.write_bytes(data)
    return destination


def _extract_7z(path: Path, destination: Path) -> None:
    _require("7z")
    destination.mkdir(parents=True, exist_ok=True)
    result = _run(["7z", "x", "-y", f"-o{destination}", str(path)])
    if result.returncode:
        raise ExtractionError(f"7z could not unpack {path}")


def _looks_like_archive(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            magic = stream.read(8)
    except OSError:
        return False
    return magic.startswith((b"PK\x03\x04", b"ustar", b"CrAU")) or path.suffix.lower() in {
        ".zip",
        ".tar",
        ".pac",
        ".ofp",
        ".ozip",
        ".lz4",
    }


def _merge_sparse_chunks(root: Path) -> None:
    groups: dict[str, list[tuple[int, Path]]] = {}
    pattern = re.compile(r"^(?P<part>[A-Za-z0-9_-]+?)(?:\.img)?_sparsechunk\.(?P<index>\d+)$")
    for directory, _, files in os.walk(root):
        for filename in files:
            match = pattern.fullmatch(filename)
            if match:
                groups.setdefault(
                    str(Path(directory) / match.group("part")), []
                ).append((int(match.group("index")), Path(directory) / filename))
    for output_name, entries in groups.items():
        entries.sort(key=lambda item: item[0])
        if [index for index, _ in entries] != list(range(len(entries))):
            raise ExtractionError(f"sparse chunk indices are not consecutive: {output_name}")
        output = Path(output_name + ".img")
        if output.exists():
            continue
        try:
            merge_sparse_chunks([path for _, path in entries], output)
        except (OSError, RuntimeError) as exc:
            raise ExtractionError(f"could not combine sparse chunks for {output.name}: {exc}") from exc
        for _, path in entries:
            path.unlink(missing_ok=True)


def _process_file(
    path: Path,
    result: ExtractionResult,
    processed: set[Path],
    source_images: dict[str, Path] | None = None,
) -> None:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if resolved in processed or not path.is_file():
        return
    processed.add(resolved)
    lower = path.name.lower()
    if lower == "payload.bin" or _magic(path, 4) == b"CrAU":
        images = _extract_payload(path, result.root / "partitions", source_images)
        for image in images:
            result.raw_images[_partition_name(image)] = image
        return
    if lower.endswith(".new.dat.br"):
        plain = path.with_suffix("")
        _brotli_file(path, plain)
        transfer = path.with_name(path.name[: -len(".new.dat.br")] + ".transfer.list")
        if transfer.exists():
            _extract_new_dat(plain, transfer, result.root / "partitions")
        return
    if lower.endswith(".new.dat"):
        transfer = path.with_name(path.name[: -len(".new.dat")] + ".transfer.list")
        if transfer.exists():
            _extract_new_dat(path, transfer, result.root / "partitions")
        return
    if lower.endswith(".tar.md5"):
        path = _strip_md5_tar(path, result.root / "scratch")
        lower = path.name.lower()
    if lower.endswith(".tar.lz4") or lower.endswith(".lz4") and lower.endswith(".tar.lz4"):
        lz4 = _require("lz4")
        unpacked = result.root / "scratch" / path.name.removesuffix(".lz4")
        unpacked.parent.mkdir(parents=True, exist_ok=True)
        command = _run([lz4, "-d", "-c", str(path)])
        if command.returncode:
            raise ExtractionError(f"lz4 could not unpack {path}")
        unpacked.write_bytes(command.stdout)
        _process_file(unpacked, result, processed, source_images)
        return
    if lower.endswith(".zip") or _magic(path, 4).startswith(b"PK"):
        target = result.root / "archives" / path.stem
        _safe_extract_zip(path, target)
        return
    if lower.endswith(".tar"):
        target = result.root / "archives" / path.stem
        _safe_extract_tar(path, target)
        return
    if lower.endswith(".pac"):
        for item in _extract_pac(path, result.root / "pac"):
            _process_file(item, result, processed, source_images)
        return
    if lower.endswith((".ofp", ".ozip")):
        target = result.root / "archives" / path.stem
        _extract_7z(path, target)
        return
    if lower.startswith("super") or lower in {"super.img", "super_a.img", "super_b.img"}:
        image = _raw_image(path, result.root / "scratch")
        target = result.root / "super" / path.stem
        target.mkdir(parents=True, exist_ok=True)
        lpunpack = get_tool("lpunpack")
        if lpunpack:
            command = _run([lpunpack, str(image), str(target)])
            if command.returncode:
                raise ExtractionError(f"lpunpack could not unpack {path}")
        else:
            try:
                from tools.dynamic_partitions import unpack_super

                outputs = unpack_super(image, target)
            except (OSError, RuntimeError) as exc:
                raise ExtractionError(f"could not unpack dynamic partitions: {exc}") from exc
            for output in outputs:
                _process_file(output, result, processed, source_images)
        return
    if path.suffix.lower() in {".img", ".bin"} or _is_ext4(path) or _is_erofs(path) or _is_sparse(path):
        if _is_ext4(path) or _is_erofs(path) or _is_sparse(path):
            raw = _raw_image(path, result.root / "scratch")
            result.raw_images[_partition_name(path)] = raw
            _extract_partition(path, result.root / "partitions", result.root / "scratch")


def _collect_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


def extract_firmware(
    source: str | os.PathLike[str],
    work_dir: str | os.PathLike[str] = "work",
    source_images: dict[str, Path] | None = None,
) -> ExtractionResult:
    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise ExtractionError(f"input does not exist: {source_path}")
    if source_path.is_dir():
        result = ExtractionResult(source_path, source=source_path)
    else:
        root = Path(work_dir).expanduser() / "extracted"
        root.mkdir(parents=True, exist_ok=True)
        result = ExtractionResult(root, source=source_path)
        result.root.joinpath("input").mkdir(parents=True, exist_ok=True)
        copied = result.root / "input" / source_path.name
        if copied.resolve() != source_path:
            shutil.copy2(source_path, copied)
    result.root.joinpath("partitions").mkdir(parents=True, exist_ok=True)
    result.root.joinpath("scratch").mkdir(parents=True, exist_ok=True)
    processed: set[Path] = set()
    if source_path.is_file():
        _process_file(source_path, result, processed, source_images)
    rounds = 0
    while rounds < 4:
        rounds += 1
        _merge_sparse_chunks(result.root)
        before = len(processed)
        for path in _collect_files(result.root):
            try:
                if path.resolve() == source_path:
                    continue
            except OSError:
                pass
            if _looks_like_archive(path) or path.name.lower().endswith((".img", ".bin", ".new.dat", ".new.dat.br", ".pac")):
                _process_file(path, result, processed, source_images)
        if len(processed) == before:
            break
    partitions_dir = result.root / "partitions"
    result.partitions = {path.name: path for path in partitions_dir.iterdir() if path.is_dir()}
    for image in partitions_dir.glob("*.img"):
        result.raw_images.setdefault(_partition_name(image), image)
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Extract Android firmware and partition images")
    parser.add_argument("input")
    parser.add_argument("--work-dir", default="work")
    args = parser.parse_args(argv)
    try:
        result = extract_firmware(args.input, args.work_dir)
    except ExtractionError as exc:
        parser.error(str(exc))
    for name, path in sorted(result.partitions.items()):
        print(f"{name}\t{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
