from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

from .common import NopsgsiError, copy_tree

LOG = logging.getLogger("nopsgsi.merger")
PARTITION_TARGETS = {
    "product": "product",
    "system_ext": "system_ext",
    "mi_ext": "mi_ext",
    "my_product": "my_product",
    "my_region": "my_region",
    "tr_product": "tr_product",
    "tr_mi": "tr_mi",
    "tr_region": "tr_region",
}


def _pick(partitions: dict[str, Path], stem: str) -> Path | None:
    for name in (f"{stem}_a", f"{stem}_b", stem):
        if name in partitions:
            return partitions[name]
    return None


def _clear_conflicting_link(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists() and not path.is_dir():
        path.unlink()


def _relative_paths(root: Path):
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in dirs + files:
            item = base / name
            yield item, "/" + item.relative_to(root).as_posix()


def generate_metadata(root: Path, file_contexts: Path, fs_config: Path) -> None:
    """Write complete path metadata with conservative system_file fallbacks."""
    context_lines = []
    for source in root.rglob("*file_contexts*"):
        if not source.is_file() or source == file_contexts:
            continue
        for line in source.read_text(errors="replace").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and stripped not in context_lines:
                context_lines.append(stripped)
    context_lines.extend([
        r"/ u:object_r:rootfs:s0",
        r"/system(/.*)? u:object_r:system_file:s0",
        r"/product(/.*)? u:object_r:system_file:s0",
        r"/system_ext(/.*)? u:object_r:system_file:s0",
        r"/mi_ext(/.*)? u:object_r:system_file:s0",
        r"/my_product(/.*)? u:object_r:system_file:s0",
        r"/my_region(/.*)? u:object_r:system_file:s0",
        r"/tr_product(/.*)? u:object_r:system_file:s0",
        r"/tr_mi(/.*)? u:object_r:system_file:s0",
        r"/tr_region(/.*)? u:object_r:system_file:s0",
    ])
    fs_lines = []
    seen = set()
    for item, android_path in _relative_paths(root):
        try:
            metadata = item.lstat()
        except OSError:
            continue
        mode = stat.S_IMODE(metadata.st_mode)
        uid, gid = metadata.st_uid, metadata.st_gid
        if android_path.startswith("/system/apex/") and android_path.endswith(".apex"):
            uid, gid, mode = 0, 0, 0o644
        fs_lines.append(f"{android_path.lstrip('/')} {uid} {gid} {mode:o} 0")
        escaped = re.escape(android_path).replace(r"/", "/")
        if android_path not in seen:
            context_lines.append(f"{escaped} u:object_r:system_file:s0")
            seen.add(android_path)
    file_contexts.parent.mkdir(parents=True, exist_ok=True)
    file_contexts.write_text("\n".join(context_lines) + "\n")
    fs_config.write_text("\n".join(fs_lines) + "\n")


def merge_partitions(partitions: dict[str, Path], work_dir: Path) -> Path:
    """Merge SAR and OEM extension trees into work/system."""
    system_source = _pick(partitions, "system")
    if system_source is None:
        raise NopsgsiError("No system, system_a, or system_b partition was extracted")
    root = work_dir / "system"
    if root.exists():
        import shutil
        shutil.rmtree(root)
    root.mkdir(parents=True)
    copy_tree(system_source, root)

    for partition, target_name in PARTITION_TARGETS.items():
        source = _pick(partitions, partition)
        if source is None:
            continue
        target = root / target_name
        _clear_conflicting_link(target)
        copy_tree(source, target)
        LOG.info("Merged %s into /%s", partition, target_name)

    # A system-as-root source may contain dangling root links for these partitions.
    for partition in ("product", "system_ext"):
        target = root / partition
        if target.is_symlink() and _pick(partitions, partition) is not None:
            target.unlink()
            target.mkdir(parents=True, exist_ok=True)
    for link, target in ((root / "product", "system/product"),
                         (root / "system_ext", "system/system_ext")):
        if link.is_symlink() and not link.exists():
            if not (root / target).exists():
                link.unlink()

    metadata_root = work_dir / "metadata"
    generate_metadata(root, metadata_root / "file_contexts", metadata_root / "fs_config")
    LOG.info("Merged partition tree: %s", root)
    return root
