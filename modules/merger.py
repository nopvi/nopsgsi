"""Merge Android partitions into a system-as-root directory."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


class MergeError(RuntimeError):
    pass


@dataclass
class MergeResult:
    root: Path
    sources: dict[str, list[Path]] = field(default_factory=dict)
    file_contexts: Path | None = None
    fs_config: Path | None = None
    partition_roots: dict[str, Path] = field(default_factory=dict)


def _copy_xattrs(source: Path, destination: Path) -> None:
    try:
        names = os.listxattr(source, follow_symlinks=False)
    except (AttributeError, OSError):
        return
    for name in names:
        try:
            value = os.getxattr(source, name, follow_symlinks=False)
            os.setxattr(destination, name, value, follow_symlinks=False)
        except (AttributeError, OSError):
            pass


def _copy_stat(source: Path, destination: Path) -> None:
    try:
        shutil.copystat(source, destination, follow_symlinks=False)
    except OSError:
        pass
    try:
        stat = source.stat(follow_symlinks=False)
        os.chown(destination, stat.st_uid, stat.st_gid, follow_symlinks=False)
    except (AttributeError, OSError):
        pass
    _copy_xattrs(source, destination)


def _remove_destination(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_entry(source: Path, destination: Path, overwrite: bool = True) -> None:
    if source.is_symlink():
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            if not overwrite:
                return
            _remove_destination(destination)
        destination.symlink_to(os.readlink(source))
        _copy_stat(source, destination)
        return
    if source.is_dir():
        if destination.exists() and not destination.is_dir():
            if not overwrite:
                return
            _remove_destination(destination)
        destination.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            _copy_entry(child, destination / child.name, overwrite=overwrite)
        _copy_stat(source, destination)
        return
    if source.is_file():
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            if not overwrite:
                return
            _remove_destination(destination)
        shutil.copyfile(source, destination, follow_symlinks=False)
        _copy_stat(source, destination)


def _partition_sources(root: Path) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    partition_dir = root / "partitions"
    if partition_dir.is_dir():
        for child in sorted(partition_dir.iterdir()):
            if child.is_dir():
                found.setdefault(child.name, []).append(child)
    ignored = {"input", "archives", "scratch", "pac", "super", "partitions"}
    for child in sorted(root.iterdir()):
        if child.name in ignored or not child.is_dir():
            continue
        if child.name in {"system", "product", "system_ext", "mi_ext", "my_product", "tr_product"}:
            found.setdefault(child.name, []).append(child)
    return found


def _select_sources(found: dict[str, list[Path]], names: list[str]) -> list[Path]:
    selected: list[Path] = []
    for name in names:
        selected.extend(found.get(name, []))
    return selected


def _read_metadata(source: Path, names: tuple[str, ...]) -> list[str]:
    lines: list[str] = []
    for name in names:
        path = source / name
        if not path.is_file():
            continue
        try:
            content = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in content:
            if line.strip() and line not in lines:
                lines.append(line)
    return lines


def _generated_fs_config(root: Path) -> list[str]:
    lines = []
    for path in sorted(root.rglob("*")):
        relative = "/" + path.relative_to(root).as_posix()
        try:
            stat = path.stat(follow_symlinks=False)
        except OSError:
            continue
        mode = stat.st_mode & 0o7777
        lines.append(f"{relative} {stat.st_uid} {stat.st_gid} {mode:04o} capabilities=0")
    return lines or ["/. 0 0 0755 capabilities=0"]


def _write_metadata(root: Path, file_context_lines: list[str], fs_config_lines: list[str]) -> tuple[Path, Path]:
    file_contexts = root / "file_contexts"
    fs_config = root / "fs_config"
    file_contexts.write_text("\n".join(file_context_lines or ["/. u:object_r:system_file:s0"]) + "\n")
    fs_config.write_text("\n".join(fs_config_lines or _generated_fs_config(root)) + "\n")
    selinux_dir = root / "system" / "etc" / "selinux"
    if selinux_dir.is_dir():
        (selinux_dir / "file_contexts").write_text(file_contexts.read_text())
    return file_contexts, fs_config


def merge_partitions(
    extracted_root: str | os.PathLike[str],
    work_dir: str | os.PathLike[str] = "work",
    output_name: str = "system",
    merge: bool = True,
) -> MergeResult:
    source_root = Path(extracted_root).expanduser().resolve()
    if not source_root.is_dir():
        raise MergeError(f"extracted directory does not exist: {source_root}")
    work_root = Path(work_dir).expanduser()
    output_root = work_root / (output_name if merge else "partitions")
    output_root.mkdir(parents=True, exist_ok=True)
    found = _partition_sources(source_root)
    if not found and (source_root / "system").is_dir():
        found["system"] = [source_root / "system"]
    if not found and (source_root / "etc").is_dir():
        found["system"] = [source_root]
    groups = {
        "system": ["system_a", "system_b", "system"],
        "product": ["product_a", "product_b", "product"],
        "system_ext": ["system_ext_a", "system_ext_b", "system_ext"],
        "mi_ext": ["mi_ext_a", "mi_ext_b", "mi_ext"],
        "my_product": ["my_product_a", "my_product_b", "my_product"],
        "tr_product": ["tr_product_a", "tr_product_b", "tr_product"],
    }
    selected: dict[str, list[Path]] = {}
    partition_roots: dict[str, Path] = {}
    for target, names in groups.items():
        sources = _select_sources(found, names)
        if sources:
            selected[target] = sources
            destination = output_root / target
            if not merge and target == "system":
                destination = work_root / "system"
            for index, source in enumerate(sources):
                _copy_entry(source, destination, overwrite=index == 0)
            partition_roots[target] = destination

    context_lines: list[str] = []
    fs_lines: list[str] = []
    for sources in selected.values():
        for source in sources:
            context_lines.extend(
                _read_metadata(
                    source,
                    (
                        "file_contexts",
                        "etc/selinux/file_contexts",
                        "etc/selinux/plat_file_contexts",
                    ),
                )
            )
            fs_lines.extend(_read_metadata(source, ("fs_config", "etc/fs_config", "config/fs_config")))
    context_lines = list(dict.fromkeys(context_lines))
    fs_lines = list(dict.fromkeys(fs_lines))
    metadata_root = output_root if merge else partition_roots.get("system", work_root / "system")
    file_contexts, fs_config = _write_metadata(metadata_root, context_lines, fs_lines)
    root = output_root if merge else partition_roots.get("system", work_root / "system")
    if "system" not in partition_roots:
        raise MergeError("firmware contains no system partition")
    return MergeResult(root, selected, file_contexts, fs_config, partition_roots)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Merge extracted Android partitions")
    parser.add_argument("extracted")
    parser.add_argument("--work-dir", default="work")
    args = parser.parse_args(argv)
    try:
        result = merge_partitions(args.extracted, args.work_dir)
    except MergeError as exc:
        parser.error(str(exc))
    for name, sources in result.sources.items():
        print(f"{name}: {', '.join(str(path) for path in sources)}")
    print(result.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
