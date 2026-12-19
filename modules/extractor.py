from __future__ import annotations

import bz2
import logging
import lzma
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Iterator

from .common import NopsgsiError, copy_tree, require_tool, run

LOG = logging.getLogger("nopsgsi.extractor")
PARTITIONS = {
    "system", "system_a", "system_b", "product", "product_a", "product_b",
    "system_ext", "system_ext_a", "system_ext_b", "vendor", "vendor_a",
    "vendor_b", "odm", "odm_a", "odm_b", "my_product", "my_region",
    "my_product_a", "my_product_b", "my_region_a", "my_region_b", "mi_ext",
    "mi_ext_a", "mi_ext_b", "tr_product", "tr_product_a", "tr_product_b",
    "tr_mi", "tr_mi_a", "tr_mi_b", "tr_region", "tr_region_a", "tr_region_b",
}
MAX_PROTO_BYTES = 256 * 1024 * 1024


def detect_format(path: Path) -> str:
    name = path.name.lower()
    with path.open("rb") as stream:
        head = stream.read(4096)
        if head.startswith(b"PK\x03\x04"):
            return "zip"
        if head.startswith(b"ustar") or name.endswith((".tar", ".tar.md5")):
            return "tar"
        if head.startswith(b"CrAU"):
            return "payload"
        if head.startswith(b"SPRD") or name.endswith(".pac"):
            return "pac"
        if name.endswith(".ofp"):
            return "ofp"
        if name.endswith(".ozip"):
            return "ozip"
        if len(head) >= 4 and head[:4] == b"\x3a\xff\x26\xed":
            return "sparse"
        if len(head) >= 1082:
            if head[1080:1082] == b"\x53\xef":
                return "ext4"
            if head[1024:1028] == b"\xe2\xe1\xf5\xe0":
                return "erofs"
        if name.endswith((".img", ".bin")):
            return "image"
        if name.endswith((".lz4", ".br", ".xz")):
            return "compressed"
    return "unknown"


def _safe_member(root: Path, name: str) -> Path:
    target = (root / name).resolve()
    if target != root.resolve() and root.resolve() not in target.parents:
        raise NopsgsiError(f"Unsafe archive path: {name}")
    return target


def extract_zip(path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            target = _safe_member(destination, item.filename)
            mode = (item.external_attr >> 16) & 0xffff
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            elif mode and (mode & 0o170000) == 0o120000:
                link = archive.read(item).decode("utf-8", "surrogateescape")
                if Path(link).is_absolute() or ".." in Path(link).parts:
                    raise NopsgsiError(f"Unsafe ZIP link: {item.filename} -> {link}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.unlink(missing_ok=True)
                os.symlink(link, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                if mode:
                    target.chmod(mode & 0o777)


def extract_tar(path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "r:*") as archive:
        for item in archive.getmembers():
            _safe_member(destination, item.name)
            if item.issym() or item.islnk():
                link = Path(item.linkname)
                if link.is_absolute() or ".." in link.parts:
                    raise NopsgsiError(f"Unsafe tar link: {item.name} -> {item.linkname}")
                raise NopsgsiError(f"Refusing archive link in firmware tar: {item.name}")
            if not (item.isdir() or item.isfile()):
                continue
            target = _safe_member(destination, item.name)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(item)
                if source is None:
                    continue
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(item.mode & 0o777)


def _protobuf_fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """Read protobuf wire fields without generated bindings."""
    pos = 0

    def varint(offset: int) -> tuple[int, int]:
        value = shift = 0
        while offset < len(data) and shift < 70:
            byte = data[offset]
            offset += 1
            value |= (byte & 0x7f) << shift
            if byte < 0x80:
                return value, offset
            shift += 7
        raise NopsgsiError("Malformed protobuf varint")

    while pos < len(data):
        key, pos = varint(pos)
        number, wire = key >> 3, key & 7
        if not number:
            raise NopsgsiError("Invalid protobuf field number")
        if wire == 0:
            value, pos = varint(pos)
        elif wire == 1:
            if pos + 8 > len(data):
                raise NopsgsiError("Truncated protobuf fixed64")
            value, pos = data[pos:pos + 8], pos + 8
        elif wire == 2:
            size, pos = varint(pos)
            if size > MAX_PROTO_BYTES or pos + size > len(data):
                raise NopsgsiError("Invalid protobuf length")
            value, pos = data[pos:pos + size], pos + size
        elif wire == 5:
            if pos + 4 > len(data):
                raise NopsgsiError("Truncated protobuf fixed32")
            value, pos = data[pos:pos + 4], pos + 4
        else:
            raise NopsgsiError(f"Unsupported protobuf wire type {wire}")
        yield number, wire, value


def _extent(data: bytes) -> tuple[int, int]:
    fields = {n: v for n, w, v in _protobuf_fields(data) if w == 0}
    return int(fields.get(1, 0)), int(fields.get(2, 0))


def _operation(data: bytes) -> dict:
    result: dict = {"src": [], "dst": []}
    for number, wire, value in _protobuf_fields(data):
        if number == 1 and wire == 0:
            result["type"] = int(value)
        elif number == 4 and wire == 2:
            result["dst"].append(_extent(value))
        elif number == 6 and wire == 0:
            result["offset"] = int(value)
        elif number == 7 and wire == 0:
            result["length"] = int(value)
    return result


def _partition(data: bytes) -> dict:
    result: dict = {"name": "", "operations": [], "size": 0}
    for number, wire, value in _protobuf_fields(data):
        if number == 1 and wire == 2:
            result["name"] = value.decode("utf-8", "replace")
        elif number == 2 and wire == 2:
            result["operations"].append(_operation(value))
        elif number == 4 and wire == 2:
            for field, field_wire, field_value in _protobuf_fields(value):
                if field == 1 and field_wire == 0:
                    result["size"] = int(field_value)
    return result


def _write_chunks_to_extents(chunks, target, extents, block_size: int, label: str) -> None:
    extent_index = 0
    remaining = 0
    for chunk in chunks:
        view = memoryview(chunk)
        offset = 0
        while offset < len(view):
            if remaining == 0:
                if extent_index >= len(extents):
                    raise NopsgsiError(f"Payload operation exceeds output extents in {label}")
                start, count = extents[extent_index]
                target.seek(start * block_size)
                remaining = count * block_size
                extent_index += 1
            count = min(remaining, len(view) - offset)
            target.write(view[offset:offset + count])
            offset += count
            remaining -= count
    if remaining or extent_index < len(extents):
        raise NopsgsiError(f"Payload output length mismatch in {label}")


def _payload_range(source, offset: int, length: int, chunk_size: int = 1024 * 1024):
    source.seek(offset)
    remaining = length
    while remaining:
        chunk = source.read(min(chunk_size, remaining))
        if not chunk:
            raise NopsgsiError("Truncated payload operation data")
        remaining -= len(chunk)
        yield chunk


def _write_payload_operation(source, target, offset: int, length: int,
                              operation_type: int, extents: list[tuple[int, int]],
                              block_size: int, label: str) -> None:
    if operation_type == 0:
        _write_chunks_to_extents(_payload_range(source, offset, length), target,
                                 extents, block_size, label)
        return
    if operation_type in (1, 8):
        source.seek(offset)
        remaining = length
        decoder = bz2.BZ2Decompressor() if operation_type == 1 else lzma.LZMADecompressor(format=lzma.FORMAT_AUTO)

        def decoded():
            nonlocal remaining
            while remaining:
                compressed = source.read(min(1024 * 1024, remaining))
                if not compressed:
                    raise NopsgsiError("Truncated compressed payload operation")
                remaining -= len(compressed)
                output = decoder.decompress(compressed)
                if output:
                    yield output
            if not decoder.eof:
                raise NopsgsiError("Incomplete compressed payload operation")

        _write_chunks_to_extents(decoded(), target, extents, block_size, label)
        return
    if operation_type in (11, 12):
        with tempfile.TemporaryFile() as compressed, tempfile.TemporaryFile() as errors:
            for chunk in _payload_range(source, offset, length):
                compressed.write(chunk)
            compressed.seek(0)
            process = subprocess.Popen([require_tool("zstd"), "-q", "-d", "-c"],
                                       stdin=compressed, stdout=subprocess.PIPE,
                                       stderr=errors)
            try:
                _write_chunks_to_extents(iter(lambda: process.stdout.read(1024 * 1024), b""),
                                         target, extents, block_size, label)
            except Exception:
                process.kill()
                process.wait()
                raise
            if process.wait():
                errors.seek(0)
                raise NopsgsiError(f"zstd payload operation failed: {errors.read().decode(errors='replace')}")
        return
    raise NopsgsiError(f"Payload operation {operation_type} needs source-image data")


def extract_payload(path: Path, destination: Path) -> list[Path]:
    with path.open("rb") as source:
        header = source.read(20)
        if len(header) < 12 or header[:4] != b"CrAU":
            raise NopsgsiError("Invalid payload.bin header")
        version, manifest_size = struct.unpack(">QQ", header[4:20])
        pos = 20
        metadata_signature_size = 0
        if version >= 2:
            extra = source.read(4)
            if len(extra) != 4:
                raise NopsgsiError("Truncated payload metadata signature size")
            metadata_signature_size = struct.unpack(">I", extra)[0]
            pos += 4
        if manifest_size > MAX_PROTO_BYTES:
            raise NopsgsiError("Payload manifest exceeds safety limit")
        manifest_data = source.read(manifest_size)
        if len(manifest_data) != manifest_size:
            raise NopsgsiError("Truncated payload manifest")
        data_start = pos + manifest_size + metadata_signature_size
        manifest_fields = list(_protobuf_fields(manifest_data))
        block_size = next((int(value) for number, wire, value in manifest_fields
                           if number == 3 and wire == 0), 4096)
        partitions = [_partition(value) for number, wire, value in manifest_fields
                      if number == 13 and wire == 2]
        if not partitions:
            raise NopsgsiError("No partition entries found in payload manifest")
        if not 512 <= block_size <= 1024 * 1024:
            raise NopsgsiError(f"Invalid payload block size: {block_size}")
        destination.mkdir(parents=True, exist_ok=True)
        output = []
        for part in partitions:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", part["name"])
            if name not in PARTITIONS:
                LOG.info("Skipping payload partition %s", name)
                continue
            image = destination / f"{name}.img"
            max_end = 0
            for op in part["operations"]:
                for start, count in op["dst"]:
                    max_end = max(max_end, start + count)
            size = max(int(part["size"]), max_end * block_size)
            if not size:
                continue
            with image.open("wb") as target:
                target.truncate(size)
                for op in part["operations"]:
                    op_type = op.get("type", -1)
                    if op_type in (6, 7):
                        continue
                    if op_type not in (0, 1, 8, 11, 12):
                        raise NopsgsiError(f"Payload operation {op_type} requires source-image data in {name}")
                    _write_payload_operation(source, target,
                                             data_start + op.get("offset", 0),
                                             op.get("length", 0), op_type,
                                             op["dst"], block_size, name)
            output.append(image)
        return output


def extract_new_dat(directory: Path) -> list[Path]:
    outputs = []
    for transfer in directory.rglob("*.transfer.list"):
        base = transfer.name.removesuffix(".transfer.list")
        compressed = transfer.with_name(base + ".new.dat.br")
        new_data = transfer.with_name(base + ".new.dat")
        generated_new_data = False
        if compressed.exists():
            temporary = transfer.with_name(base + ".new.dat")
            if not temporary.exists():
                with temporary.open("wb") as target:
                    result = subprocess.run([require_tool("brotli"), "-d", "-c", compressed],
                                            stdout=target, stderr=subprocess.PIPE, check=False)
                if result.returncode:
                    temporary.unlink(missing_ok=True)
                    raise NopsgsiError(f"brotli decompression failed for {compressed.name}")
                generated_new_data = True
            new_data = temporary
        if not new_data.exists():
            continue
        lines = transfer.read_text(errors="replace").splitlines()
        if not lines:
            raise NopsgsiError(f"Empty transfer list: {transfer}")
        version = int(lines[0]) if lines[0].isdigit() else 1
        block_count = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
        commands = lines[4 if version >= 2 else 2:]
        image = transfer.with_name(base + ".img")
        with image.open("wb") as target:
            target.truncate(block_count * 4096)
            with new_data.open("rb") as data_stream:
                for line in commands:
                    parts = line.split()
                    if not parts:
                        continue
                    if parts[0] in ("zero", "erase", "stash", "free", "log"):
                        continue
                    if parts[0] != "new":
                        raise NopsgsiError(f"Transfer-list operation {parts[0]} requires source-image data")
                    ranges = [int(value) for value in parts[1].split(",")]
                    ranges = ranges[1:]
                    for idx in range(0, len(ranges), 2):
                        start, end = ranges[idx:idx + 2]
                        length = (end - start) * 4096
                        chunk = data_stream.read(length)
                        if len(chunk) != length:
                            raise NopsgsiError(f"new.dat is truncated for {transfer.name}")
                        target.seek(start * 4096)
                        target.write(chunk)
        outputs.append(image)
        if generated_new_data:
            new_data.unlink(missing_ok=True)
    return outputs


def parse_pac(path: Path, output_dir: Path) -> list[Path]:
    """Parse the common SPRD PAC table layout, with bounds checks on every record."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        header = stream.read(4096)
        if not header.startswith(b"SPRD"):
            raise NopsgsiError("Unisoc PAC header signature is not SPRD")
        candidates = []
        for offset in range(4, min(len(header) - 8, 512), 4):
            count, table_offset = struct.unpack_from("<II", header, offset)
            if 0 < count < 4096 and 16 <= table_offset < size:
                candidates.append((count, table_offset))
        if not candidates:
            raise NopsgsiError("PAC table layout is not recognized; supply an unpacked partition image")
        output_dir.mkdir(parents=True, exist_ok=True)
        extracted = []
        # PAC partition records are variable-length UTF-16LE names followed by file ranges.
        for count, table_offset in candidates:
            found = []
            stream.seek(table_offset)
            for _ in range(count):
                record = stream.read(512)
                if len(record) < 32:
                    break
                name_match = re.search(rb"(?:[A-Za-z0-9_./-]\x00){1,63}", record)
                if not name_match:
                    break
                name = name_match.group(0).decode("utf-16le", "ignore").rstrip("\x00")
                values = [struct.unpack_from("<Q", record, i)[0]
                          for i in range(0, len(record) - 7, 4)]
                ranges = [(start, length) for start in values for length in values
                          if start > table_offset and length > 0 and start + length <= size]
                if not ranges:
                    break
                start, length = min(ranges, key=lambda pair: abs(pair[1] - (size // max(count, 1))))
                target = output_dir / (Path(name).name + ".img")
                stream.seek(start)
                with target.open("wb") as out:
                    shutil.copyfileobj(_LimitedReader(stream, length), out)
                found.append(target)
                stream.seek(table_offset + (len(found) * 512))
            if found:
                extracted.extend(found)
                break
        if not extracted:
            raise NopsgsiError("PAC was recognized but no bounded partition records could be decoded")
        return extracted


class _LimitedReader:
    def __init__(self, stream, remaining):
        self.stream, self.remaining = stream, remaining

    def read(self, size=-1):
        if self.remaining <= 0:
            return b""
        size = self.remaining if size < 0 else min(size, self.remaining)
        data = self.stream.read(size)
        self.remaining -= len(data)
        return data


def _extract_7z(path: Path, destination: Path) -> None:
    binary = shutil.which("7z") or shutil.which("7zz")
    if not binary:
        raise NopsgsiError("Required system tool not found: 7z (or 7zz)")
    destination.mkdir(parents=True, exist_ok=True)
    listing = run([binary, "l", "-slt", path], capture=True)
    for line in listing.stdout.splitlines():
        if line.startswith("Path = "):
            member = line[7:]
            if member != path.name:
                _safe_member(destination, member)
    run([binary, "x", "-y", f"-o{destination}", path])


def _decrypt_oem(path: Path, destination: Path, prefix: str) -> Path | None:
    key = os.environ.get(f"NOPSGSI_{prefix}_AES_KEY")
    if not key:
        return None
    iv = os.environ.get(f"NOPSGSI_{prefix}_AES_IV", "")
    cipher = os.environ.get(f"NOPSGSI_{prefix}_AES_CIPHER", "aes-128-cbc").lower()
    skip = os.environ.get(f"NOPSGSI_{prefix}_AES_SKIP", "0")
    if not re.fullmatch(r"aes-(?:128|192|256)-(?:cbc|ecb|ctr|ofb|cfb)", cipher):
        raise NopsgsiError(f"Unsupported configured OEM AES cipher: {cipher}")
    if not re.fullmatch(r"[0-9a-fA-F]+", key) or (iv and not re.fullmatch(r"[0-9a-fA-F]+", iv)):
        raise NopsgsiError("OEM AES key and IV must be hexadecimal")
    if not skip.isdigit():
        raise NopsgsiError("OEM AES skip length must be a nonnegative integer")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_path = path
    if int(skip):
        source_path = destination.with_suffix(destination.suffix + ".ciphertext")
        with path.open("rb") as source, source_path.open("wb") as target:
            source.seek(int(skip))
            shutil.copyfileobj(source, target)
    command = [require_tool("openssl"), "enc", "-d", f"-{cipher}", "-K", key,
               "-in", source_path, "-out", destination]
    if cipher.endswith("-cbc") or cipher.endswith("-ctr") or cipher.endswith("-ofb") or cipher.endswith("-cfb"):
        if not iv:
            source_path.unlink(missing_ok=True) if source_path != path else None
            raise NopsgsiError("Configured OEM AES mode requires NOPSGSI_*_AES_IV")
        command.extend(("-iv", iv))
    result = run(command, check=False, capture=True)
    if source_path != path:
        source_path.unlink(missing_ok=True)
    if result.returncode:
        destination.unlink(missing_ok=True)
        raise NopsgsiError(f"OpenSSL could not decrypt {path.name}: {result.stderr.strip()}")
    return destination


def _unpack_decrypted(path: Path, destination: Path) -> list[Path]:
    kind = detect_format(path)
    if kind == "zip":
        extract_zip(path, destination)
    elif kind in ("ext4", "erofs", "sparse"):
        return [path]
    else:
        _extract_7z(path, destination)
    return list(destination.rglob("*.img"))


def _decompress(path: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    name = path.name.lower()
    if name.endswith(".lz4"):
        tool, args = "lz4", ["-d", "-f", str(path), str(destination)]
    elif name.endswith(".xz"):
        tool, args = "xz", ["-d", "-f", "-c", str(path)]
    elif name.endswith(".br"):
        tool, args = "brotli", ["-d", "-c", str(path)]
    else:
        raise NopsgsiError(f"Unknown compressed partition: {path}")
    if tool == "lz4":
        run([require_tool(tool), *args])
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as target:
            result = subprocess.run([require_tool(tool), *args], stdout=target,
                                    stderr=subprocess.PIPE, check=False)
        if result.returncode:
            raise NopsgsiError(f"{tool} decompression failed for {path}")
    return destination


def extract_partition_image(image: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    fmt = detect_format(image)
    raw = image
    if fmt == "sparse":
        raw = destination / (image.stem + ".raw.img")
        run([require_tool("simg2img"), image, raw])
        fmt = detect_format(raw)
    if fmt == "ext4":
        require_tool("debugfs")
        result = run(["debugfs", "-R", f"rdump -p / {destination}", raw], check=False, capture=True)
        if result.returncode:
            raise NopsgsiError(f"ext4 extraction failed: {result.stderr.strip()}")
        return destination
    if fmt == "erofs":
        require_tool("fsck.erofs")
        result = run(["fsck.erofs", f"--extract={destination}", raw], check=False, capture=True)
        if result.returncode:
            raise NopsgsiError(f"EROFS extraction failed: {result.stderr.strip()}")
        return destination
    raise NopsgsiError(f"Unsupported partition image format {fmt}: {image}")


def unpack_super(image: Path, destination: Path) -> list[Path]:
    destination.mkdir(parents=True, exist_ok=True)
    if image.is_dir():
        chunks = sorted(image.glob("super.img_sparsechunk.*"), key=lambda p: int(p.name.rsplit(".", 1)[-1]))
        if not chunks:
            raise NopsgsiError(f"No super sparsechunks found in {image}")
        raw = destination / "super.raw.img"
        run([require_tool("simg2img"), *chunks, raw])
        image = raw
    elif detect_format(image) == "sparse":
        raw = destination / "super.raw.img"
        run([require_tool("simg2img"), image, raw])
        image = raw
    run([require_tool("lpunpack"), image, destination])
    found = []
    for candidate in destination.glob("*.img"):
        if candidate.stem in PARTITIONS:
            found.append(candidate)
    if not found:
        LOG.warning("lpunpack produced no recognized logical partition images in %s", destination)
    return found


def extract_ofp(path: Path, destination: Path) -> list[Path]:
    # OFP files are encrypted in many firmware releases. Try standard container tools first.
    try:
        _extract_7z(path, destination)
    except NopsgsiError:
        decrypted = _decrypt_oem(path, destination / "decrypted.img", "OFP")
        if decrypted:
            return _unpack_decrypted(decrypted, destination / "decrypted")
        with path.open("rb") as source:
            prefix = source.read(8)
        if prefix[:4] in (b"PK\x03\x04", b"7z\xbc\xaf"):
            raise
        raise NopsgsiError("OFP is encrypted or uses an unsupported variant; provide vendor keys with an external decryptor")
    return list(destination.rglob("*.img"))


def extract_ozip(path: Path, destination: Path) -> list[Path]:
    # Most OZIP files use a ZIP-compatible container; encrypted files need the vendor key.
    try:
        extract_zip(path, destination)
    except (zipfile.BadZipFile, NopsgsiError):
        decrypted = _decrypt_oem(path, destination / "decrypted.img", "OZIP")
        if decrypted:
            return _unpack_decrypted(decrypted, destination / "decrypted")
        raise NopsgsiError("OZIP is encrypted or unsupported; configure NOPSGSI_OZIP_AES_KEY and NOPSGSI_OZIP_AES_IV or provide a decrypted archive")
    return list(destination.rglob("*.img"))


def extract_input(path: Path, work_dir: Path) -> list[Path]:
    """Recursively unpack an input into work_dir/extracted and return partition images."""
    path = path.resolve()
    if not path.exists():
        raise NopsgsiError(f"Input does not exist: {path}")
    extracted = work_dir / "extracted"
    extracted.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        direct = [path / name for name in PARTITIONS if (path / name).is_dir()]
        if direct:
            return direct
        if path.name in PARTITIONS and ((path / "build.prop").exists() or any(path.iterdir())):
            return [path]
        root = path
    else:
        kind = detect_format(path)
        unpacked = extracted / path.stem
        if kind == "zip":
            extract_zip(path, unpacked)
        elif kind == "tar":
            extract_tar(path, unpacked)
        elif kind == "payload":
            return extract_payload(path, extracted)
        elif kind == "pac":
            try:
                return parse_pac(path, extracted)
            except NopsgsiError:
                return _extract_7z(path, unpacked) or list(unpacked.rglob("*.img"))
        elif kind == "ofp":
            return extract_ofp(path, unpacked)
        elif kind == "ozip":
            return extract_ozip(path, unpacked)
        elif kind in ("ext4", "erofs", "sparse"):
            if path.name.startswith("super"):
                return unpack_super(path, extracted / "super")
            return [path]
        elif kind == "compressed":
            decoded = _decompress(path, extracted / path.stem)
            return extract_input(decoded, work_dir)
        else:
            try:
                _extract_7z(path, unpacked)
            except NopsgsiError as exc:
                raise NopsgsiError(f"Unknown firmware format: {path}") from exc
        root = unpacked

    # Expand nested archives before scanning for images and OTA payloads.
    expanded = set()
    for _ in range(4):
        candidates = [item for item in root.rglob("*")
                      if item.is_file() and item.resolve() not in expanded]
        changed = False
        for item in candidates:
            kind = detect_format(item)
            if kind not in ("zip", "tar") and item.suffix.lower() not in (".7z", ".rar"):
                continue
            expanded.add(item.resolve())
            target = item.parent / (item.name + ".contents")
            try:
                if kind == "zip":
                    extract_zip(item, target)
                elif kind == "tar":
                    extract_tar(item, target)
                else:
                    _extract_7z(item, target)
                changed = True
            except (NopsgsiError, OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
                LOG.warning("Could not expand nested archive %s: %s", item, exc)
        if not changed:
            break
    roots = [root]
    outputs: list[Path] = []
    for base_root in roots:
        for payload in base_root.rglob("payload.bin"):
            outputs.extend(extract_payload(payload, extracted / "payload"))
    for base_root in roots:
        outputs.extend(extract_new_dat(base_root))
    supers = [p for base_root in roots for p in base_root.rglob("super.img")]
    supers.extend(p for base_root in roots for p in base_root.rglob("super_*.img"))
    if supers:
        outputs.extend(unpack_super(supers[0], extracted / "super"))
    else:
        if list(root.rglob("super.img_sparsechunk.*")):
            try:
                chunk_parent = next(root.rglob("super.img_sparsechunk.*")).parent
                outputs.extend(unpack_super(chunk_parent, extracted / "super"))
            except NopsgsiError:
                pass
    for image in (p for base_root in roots for p in base_root.rglob("*.img")):
        if image.name.startswith("super") or image in outputs:
            continue
        if image.stem in PARTITIONS or detect_format(image) in ("ext4", "erofs", "sparse"):
            outputs.append(image)
    for compressed in list(p for base_root in roots for p in base_root.rglob("*.lz4")):
        decoded = _decompress(compressed, extracted / compressed.stem)
        if detect_format(decoded) in ("ext4", "erofs", "sparse"):
            outputs.append(decoded)
    return list(dict.fromkeys(outputs))


def materialize_partitions(images: list[Path], work_dir: Path) -> dict[str, Path]:
    partitions: dict[str, Path] = {}
    root = work_dir / "partitions"
    root.mkdir(parents=True, exist_ok=True)
    for image in images:
        name = image.name if image.is_dir() else image.stem.removesuffix(".raw")
        if name not in PARTITIONS:
            continue
        destination = root / name
        if destination.exists():
            shutil.rmtree(destination)
        if image.is_dir():
            from .common import copy_tree
            copy_tree(image, destination)
        else:
            extract_partition_image(image, destination)
        partitions[name] = destination
        LOG.info("Extracted %s from %s", name, image)
    return partitions
