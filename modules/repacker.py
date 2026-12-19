from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .common import NopsgsiError, require_tool, run

LOG = logging.getLogger("nopsgsi.repacker")
ANDROID_BY_SDK = {
    28: "9", 29: "10", 30: "11", 31: "12", 32: "12L", 33: "13",
    34: "14", 35: "15", 36: "16", 37: "17",
}
DEFAULT_CONTEXTS = "u:object_r:system_file:s0"


def _read_properties(root: Path) -> dict[str, str]:
    properties = {}
    paths = [root / "build.prop", *root.glob("**/build.prop")]
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(errors="replace").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                properties.setdefault(key.strip(), value.strip())
    return properties


def _safe_token(value: str, fallback: str) -> str:
    token = re.sub(r"[^A-Za-z0-9]", "", value).upper()
    return token or fallback


def rom_identity(root: Path, rom_name: str | None = None,
                 rom_version: str | None = None) -> tuple[str, str, dict[str, str]]:
    props = _read_properties(root)
    if rom_name:
        name = rom_name
    else:
        name = (props.get("ro.build.flavor") or props.get("ro.product.name") or
                props.get("ro.product.system.name") or
                "".join((props.get("ro.product.brand", ""), props.get("ro.product.device", ""))) or
                "NOPROM")
    if rom_version:
        version = rom_version
    else:
        version = props.get("ro.build.version.release", "")
        if not version:
            sdk = props.get("ro.build.version.sdk", "")
            version = ANDROID_BY_SDK.get(int(sdk), f"SDK{sdk}") if sdk.isdigit() else "UNKNOWN"
    return _safe_token(name, "NOPROM"), _safe_token(version, "UNKNOWN"), props


def _tree_bytes(root: Path) -> int:
    total = 0
    for current, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(current) / name
            if not path.is_symlink():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    return total


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _build_date(props: dict[str, str]) -> str:
    stamp = props.get("ro.build.date.utc", "")
    if stamp.isdigit():
        try:
            return datetime.fromtimestamp(int(stamp), timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    return datetime.now(timezone.utc).isoformat()


def _info_text(image: Path, image_hash: str, props: dict[str, str],
               rom_name: str, rom_version: str, size: int) -> str:
    sdk = props.get("ro.build.version.sdk", "unknown")
    vndk = props.get("ro.vndk.version", props.get("ro.product.vndk.version", "unknown"))
    return "\n".join((
        f"ROM name: {rom_name}",
        f"Android version: {props.get('ro.build.version.release', rom_version)}",
        f"SDK version: {sdk}",
        f"VNDK version: {vndk}",
        f"Image: {image.name}",
        f"Image size: {size} bytes",
        f"SHA256: {image_hash}",
        f"Build date: {_build_date(props)}",
        "",
        "Flash with fastboot (system partition):",
        f"  fastboot flash system {image.name}",
        "  fastboot reboot",
        "",
        "For dynamic partitions, use fastbootd:",
        "  fastboot reboot fastboot",
        f"  fastboot flash system {image.name}",
        "  fastboot reboot",
        "",
    ))


def repack_system(root: Path, output_dir: Path, *, filesystem: str = "ext4",
                  sparse: bool = False, compress_level: int = 6,
                  keep_img: bool = False, rom_name: str | None = None,
                  rom_version: str | None = None, file_contexts: Path | None = None,
                  fs_config: Path | None = None) -> tuple[Path, Path]:
    if filesystem not in {"ext4", "erofs"}:
        raise NopsgsiError(f"Unsupported output filesystem: {filesystem}")
    if not 0 <= compress_level <= 9:
        raise NopsgsiError("Compression level must be between 0 and 9")
    if not root.is_dir():
        raise NopsgsiError(f"System tree does not exist: {root}")
    output_dir.mkdir(parents=True, exist_ok=True)
    name, version, props = rom_identity(root, rom_name, rom_version)
    basename = f"{name}_{version}_NOPSGSI-AB"
    image = output_dir / f"{basename}.img"
    zip_path = output_dir / f"{basename}.zip"
    image.unlink(missing_ok=True)
    work_context = file_contexts or root.parent / "metadata" / "file_contexts"
    work_fs_config = fs_config or root.parent / "metadata" / "fs_config"
    if not work_context.exists():
        work_context.parent.mkdir(parents=True, exist_ok=True)
        work_context.write_text(f"/ {DEFAULT_CONTEXTS}\n/system(/.*)? {DEFAULT_CONTEXTS}\n")
    if not work_fs_config.exists():
        work_fs_config.write_text("\n")

    with tempfile.TemporaryDirectory(prefix="nopsgsi-repack-") as tmp_name:
        tmp = Path(tmp_name)
        raw_image = tmp / "system.raw.img" if sparse else image
        if filesystem == "ext4":
            size = max(int(_tree_bytes(root) * 1.15), _tree_bytes(root) + 350 * 1024 * 1024)
            size = ((size + 4095) // 4096) * 4096
            blocks = size // 4096
            with raw_image.open("wb") as stream:
                stream.truncate(size)
            run([require_tool("mkfs.ext4"), "-F", "-L", "/", "-O", "^has_journal",
                 "-b", "4096", raw_image, str(blocks)])
            run([require_tool("e2fsdroid"), "-e", "-T", "0", "-S", work_context,
                 "-C", work_fs_config, "-a", "/", "-f", root, raw_image])
        else:
            raw_image = image
            run([require_tool("mkfs.erofs"), "-zlz4hc", f"--file-contexts={work_context}",
                 raw_image, root])
        if sparse:
            run([require_tool("img2simg"), raw_image, image])

    image_hash = _sha256(image)
    info_path = output_dir / "INFO.txt"
    info_path.write_text(_info_text(image, image_hash, props, name, version, image.stat().st_size))
    require_tool("zip")
    zip_path.unlink(missing_ok=True)
    run(["zip", "-j", "-X", f"-{compress_level}", zip_path, image, info_path], cwd=output_dir)
    run([require_tool("unzip"), "-t", zip_path], capture=True)
    info_path.unlink(missing_ok=True)
    if not keep_img:
        image.unlink(missing_ok=True)
    LOG.info("Created %s", zip_path)
    return image, zip_path
