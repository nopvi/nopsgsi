"""Create ext4 or EROFS GSI images and a flashable zip."""

from __future__ import annotations

import hashlib
import os
import re
import struct
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

from tools.bin_helper import get_tool


class RepackError(RuntimeError):
    pass


@dataclass
class RepackResult:
    image: Path | None
    zip_path: Path
    rom_name: str
    rom_version: str
    sha256: str


def _run(command: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, check=False, text=True)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def _require(tool: str) -> str:
    path = get_tool(tool)
    if not path:
        raise RepackError(f"required command is missing: {tool}")
    return path


def _properties(root: Path) -> dict[str, str]:
    candidates = [root / "system" / "build.prop", root / "build.prop"]
    candidates.extend(sorted(root.rglob("build.prop")))
    properties: dict[str, str] = {}
    for path in candidates:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, value = line.split("=", 1)
            properties.setdefault(key.strip(), value.strip())
    return properties


def _clean_name(value: str, fallback: str) -> str:
    value = re.sub(r"[^A-Za-z0-9]", "", value).upper()
    return value or fallback


def detect_rom_name(root: str | os.PathLike[str]) -> str:
    properties = _properties(Path(root).expanduser().resolve())
    for key in ("ro.product.name", "ro.product.device", "ro.build.product", "ro.product.model", "ro.product.brand"):
        if properties.get(key):
            return _clean_name(properties[key].split("-")[0], "NOPSGSI")
    return "NOPSGSI"


def detect_rom_version(root: str | os.PathLike[str]) -> str:
    properties = _properties(Path(root).expanduser().resolve())
    release = properties.get("ro.build.version.release", "")
    match = re.search(r"\d+", release)
    if match:
        return match.group(0)
    sdk = properties.get("ro.build.version.sdk", "")
    try:
        sdk_number = int(re.search(r"\d+", sdk).group(0))
    except (AttributeError, TypeError, ValueError):
        return "UNKNOWN"
    sdk_to_android = {30: "11", 31: "12", 32: "12", 33: "13", 34: "14", 35: "15", 36: "16", 37: "17"}
    return sdk_to_android.get(sdk_number, str(sdk_number))


def _tree_size(root: Path) -> int:
    size = 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                size += path.stat().st_size
            except OSError:
                pass
    return size


def _ext4_size(root: Path) -> int:
    data_size = _tree_size(root)
    size = max(data_size + 64 * 1024 * 1024, int(data_size * 1.2))
    size = max(size, 128 * 1024 * 1024)
    return (size + 4095) // 4096 * 4096


def _make_ext4(root: Path, image: Path) -> None:
    mkfs_ext4 = _require("mkfs.ext4")
    with image.open("wb") as stream:
        stream.truncate(_ext4_size(root))
    result = _run([mkfs_ext4, "-q", "-F", "-L", "system", "-d", str(root), str(image)])
    if result.returncode:
        raise RepackError(f"mkfs.ext4 failed: {result.stderr.strip()}")


def _make_erofs(root: Path, image: Path, compress_level: int) -> None:
    mkfs_erofs = _require("mkfs.erofs")
    commands = [
        [mkfs_erofs, f"-zlz4hc,level={compress_level}", str(image), str(root)],
        [mkfs_erofs, "-z", "lz4hc", str(image), str(root)],
        [mkfs_erofs, str(image), str(root)],
    ]
    for command in commands:
        result = _run(command)
        if result.returncode == 0 and image.exists():
            return
    raise RepackError(f"mkfs.erofs failed: {result.stderr.strip()}")


def _sparse_image(source: Path, destination: Path) -> None:
    block_size = 4096
    total_blocks = (source.stat().st_size + block_size - 1) // block_size
    runs: list[tuple[str, int, int]] = []
    with source.open("rb") as stream:
        for block in range(total_blocks):
            data = stream.read(block_size)
            data = data.ljust(block_size, b"\0")
            kind = "zero" if not any(data) else "raw"
            if runs and runs[-1][0] == kind and runs[-1][1] + runs[-1][2] == block:
                previous = runs[-1]
                runs[-1] = (previous[0], previous[1], previous[2] + 1)
            else:
                runs.append((kind, block, 1))
    with destination.open("wb") as output:
        output.write(
            struct.pack(
                "<IHHHHIIII",
                0xED26FF3A,
                1,
                0,
                28,
                12,
                block_size,
                total_blocks,
                len(runs),
                0,
            )
        )
        with source.open("rb") as source_stream:
            for kind, block, count in runs:
                if kind == "raw":
                    source_stream.seek(block * block_size)
                    data = source_stream.read(count * block_size).ljust(count * block_size, b"\0")
                    output.write(struct.pack("<HHII", 0xCAC1, 0, count, 12 + len(data)))
                    output.write(data)
                else:
                    output.write(struct.pack("<HHII", 0xCAC3, 0, count, 12))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _info_text(image_name: str, digest: str, fs: str) -> str:
    return (
        "nopsgsi GSI\n"
        f"Image: {image_name}\n"
        f"SHA256: {digest}\n"
        f"Filesystem: {fs}\n\n"
        "fastboot reboot fastboot\n"
        f"fastboot flash system {image_name}\n"
        "fastboot reboot\n\n"
        "fastbootd flash system "
        f"{image_name}\n"
        "fastbootd reboot\n"
    )


def _write_zip(zip_path: Path, image: Path, info: str, compress_level: int) -> None:
    method = zipfile.ZIP_STORED if compress_level == 0 else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(zip_path, "w", compression=method, compresslevel=compress_level if method else None) as archive:
        archive.writestr("INFO.txt", info)
        archive.write(image, image.name)


def repack_system(
    source_root: str | os.PathLike[str],
    output_dir: str | os.PathLike[str] = "output",
    fs: str = "ext4",
    sparse: bool = False,
    keep_img: bool = False,
    compress_level: int = 6,
    rom_name: str | None = None,
    rom_ver: str | None = None,
) -> RepackResult:
    root = Path(source_root).expanduser().resolve()
    if not root.is_dir():
        raise RepackError(f"system tree does not exist: {root}")
    fs = fs.lower()
    if fs not in {"ext4", "erofs"}:
        raise RepackError("filesystem must be ext4 or erofs")
    if not 0 <= compress_level <= 9:
        raise RepackError("compress level must be between 0 and 9")
    name = _clean_name(rom_name or detect_rom_name(root), "NOPSGSI")
    version = _clean_name(rom_ver or detect_rom_version(root), "UNKNOWN")
    destination = Path(output_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    filename = f"{name}_{version}_NOPSGSI-AB.img"
    image = destination / filename
    if fs == "ext4":
        _make_ext4(root, image)
    else:
        _make_erofs(root, image, compress_level)
    final_image = image
    if sparse:
        sparse_path = destination / f"{image.stem}.sparse.img"
        img2simg = get_tool("img2simg")
        result = _run([img2simg, str(image), str(sparse_path)]) if img2simg else None
        if result is None or result.returncode:
            _sparse_image(image, sparse_path)
        image.unlink()
        sparse_path.replace(image)
    digest = _sha256(image)
    zip_path = destination / f"{name}_{version}_NOPSGSI-AB.zip"
    _write_zip(zip_path, image, _info_text(image.name, digest, fs), compress_level)
    if not keep_img:
        image.unlink()
        final_image = None
    return RepackResult(final_image, zip_path, name, version, digest)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Repack a merged system tree")
    parser.add_argument("root")
    parser.add_argument("--output-dir", default="output")
    parser.add_argument("--fs", choices=("ext4", "erofs"), default="ext4")
    parser.add_argument("--sparse", action="store_true")
    parser.add_argument("--keep-img", action="store_true")
    parser.add_argument("--compress-level", type=int, default=6)
    parser.add_argument("--rom-name")
    parser.add_argument("--rom-ver")
    args = parser.parse_args(argv)
    try:
        result = repack_system(
            args.root,
            args.output_dir,
            args.fs,
            args.sparse,
            args.keep_img,
            args.compress_level,
            args.rom_name,
            args.rom_ver,
        )
    except RepackError as exc:
        parser.error(str(exc))
    print(result.zip_path)
    if result.image:
        print(result.image)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
