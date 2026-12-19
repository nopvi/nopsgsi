"""Named build lifecycle for the MysticGSI-style command line interface."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from modules.adb import AdbError, configure_adb
from modules.buildlock import hold
from modules.debloat import DebloatError, debloat_tree
from modules.downloader import DownloadError, download_input, remove_download
from modules.extractor import ExtractionError, extract_firmware
from modules.merger import MergeError, merge_partitions
from modules.patcher import PatchError, apply_patches
from modules.repacker import RepackError, RepackResult, repack_build


class BuildError(RuntimeError):
    pass


SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
STATE_PATH = Path("tmp") / "gsilist.json"


@dataclass
class BuildOptions:
    name: str
    source: str
    target_vndk: str = "all"
    debloat: str = "light"
    fs: str = "ext4"
    sparse: bool = False
    keep_img: bool = False
    compress_level: int = 6
    rom_name: str | None = None
    rom_ver: str | None = None
    rom_type: str = "auto"
    add: str = ""
    no_merge: bool = False
    avb_key: str | None = None
    sign_avb: bool = True
    adb_pubkey: str | None = None
    adb_insecure: bool = False
    base_firmware: str | None = None
    compress: bool = True
    keep_download: bool = False
    work_root: str = "tmp"
    output_root: str = "out"
    erofs_format: str | None = None


@dataclass
class BuildResult:
    record: dict[str, object]
    repacked: RepackResult


STATES = {
    "download": "downloading firmware",
    "extract": "extracting firmware",
    "merge": "preparing partitions",
    "patch": "patching",
    "prepare": "preparing image tree",
    "image": "making image",
    "done": "done",
}


class BuildLogger:
    def __init__(self, callback: Callable[[str], None] | None = None):
        self.progress = 0
        self.state = ""
        self.callback = callback or print

    def set_progress(self, value: int) -> None:
        self.progress = max(0, min(100, value))

    def set_state(self, state: str) -> None:
        self.state = STATES.get(state, state)
        self.callback(f"[{self.progress:3d}%] {self.state}")

    def add(self, message: str) -> None:
        for line in str(message).rstrip("\n").splitlines():
            self.callback(f"[{self.progress:3d}%] {line}")


def safe_name(value: str, what: str = "name") -> str:
    if not SAFE_NAME.fullmatch(value) or value in {".", ".."}:
        raise BuildError(
            f"invalid {what}: {value!r}; use letters, digits, dot, dash, "
            "and underscore"
        )
    return value


def display_name(value: str, fallback: str = "build") -> str:
    result = UNSAFE_NAME.sub("_", str(value)).strip("._-")
    return result[:64] or fallback


def _read_records(path: Path = STATE_PATH) -> list[dict[str, object]]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _write_records(records: list[dict[str, object]], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, indent=2) + "\n")
    temporary.replace(path)


def _upsert_record(record: dict[str, object], path: Path = STATE_PATH) -> None:
    records = [item for item in _read_records(path) if item.get("name") != record.get("name")]
    records.append(record)
    _write_records(records, path)


def _base_images(source: str, work_dir: Path) -> dict[str, Path] | None:
    if not source:
        return None
    path = Path(source).expanduser().resolve()
    if path.is_dir():
        candidates = list(path.glob("*.img"))
        if not candidates and (path / "partitions").is_dir():
            candidates = list((path / "partitions").glob("*.img"))
        result = {item.stem: item for item in candidates if item.is_file()}
        for item in candidates:
            stem = item.stem
            if stem.endswith(("_a", "_b")):
                result.setdefault(stem[:-2], item)
        return result or None
    if not path.is_file():
        raise BuildError(f"base firmware does not exist: {path}")
    base = extract_firmware(path, work_dir / "base")
    images = base.raw_images
    for name, image in list(images.items()):
        if name.endswith(("_a", "_b")):
            images.setdefault(name[:-2], image)
    return images or None


def _record(
    options: BuildOptions,
    work_dir: Path,
    output_dir: Path,
    output_name: str,
    partition_roots: dict[str, Path],
    result: RepackResult,
) -> dict[str, object]:
    return {
        "name": options.name,
        "source": options.source,
        "work_dir": str(work_dir.resolve()),
        "output_dir": str(output_dir.resolve()),
        "output_name": output_name,
        "output": str(result.image.resolve()) if result.image else None,
        "zip": str(result.zip_path.resolve()) if result.zip_path else None,
        "images": {name: str(path.resolve()) for name, path in result.images.items()},
        "partition_roots": {name: str(path.resolve()) for name, path in partition_roots.items()},
        "target_vndk": options.target_vndk,
        "debloat": options.debloat,
        "fs": options.fs,
        "erofs_format": options.erofs_format,
        "sparse": options.sparse,
        "keep_img": options.keep_img,
        "compress_level": options.compress_level,
        "rom_name": result.rom_name,
        "rom_ver": result.rom_version,
        "rom_type": options.rom_type,
        "add": options.add,
        "no_merge": options.no_merge,
        "sign_avb": options.sign_avb,
        "avb_key": options.avb_key,
        "compress": options.compress,
    }


def build(options: BuildOptions, logger: BuildLogger | None = None) -> BuildResult:
    options.name = safe_name(options.name, "build name")
    if options.add:
        options.add = display_name(options.add)
    if options.erofs_format:
        options.fs = "erofs"
    work_dir = Path(options.work_root).expanduser().resolve() / options.name
    output_dir = Path(options.output_root).expanduser().resolve() / options.name
    if work_dir.exists():
        shutil.rmtree(work_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    log = logger or BuildLogger()
    download_result = None
    try:
        log.set_progress(5)
        log.set_state("download")
        download_result = download_input(options.source, work_dir)
        log.set_progress(20)
        log.set_state("extract")
        base_images = _base_images(options.base_firmware, work_dir) if options.base_firmware else None
        extracted = extract_firmware(download_result.path, work_dir, base_images)
        log.set_progress(40)
        log.set_state("merge")
        merged = merge_partitions(extracted.root, work_dir, merge=not options.no_merge)
        log.set_progress(55)
        log.set_state("patch")
        patched = apply_patches(merged.root, options.target_vndk)
        log.add(f"VNDK APEX: {len(patched.copied_apex)}")
        if options.adb_pubkey or options.adb_insecure:
            try:
                configure_adb(
                    merged.root,
                    public_key=options.adb_pubkey,
                    insecure=options.adb_insecure,
                )
            except AdbError as exc:
                raise BuildError(str(exc)) from exc
        log.set_progress(70)
        log.set_state("prepare")
        debloat_root = merged.root
        if options.debloat not in {"none", "light", "aggressive"}:
            raise BuildError(f"invalid debloat mode: {options.debloat}")
        debloat_tree(debloat_root, options.debloat)
        partition_roots = (
            merged.partition_roots if options.no_merge else {"system": merged.root}
        )
        output_name = display_name(
            f"{options.name}{('-' + options.add) if options.add else ''}-NOPSGSI-AB"
        )
        log.set_progress(85)
        log.set_state("image")
        repacked = repack_build(
            partition_roots,
            output_dir,
            fs=options.fs,
            sparse=options.sparse,
            keep_img=options.keep_img,
            compress_level=options.compress_level,
            rom_name=options.rom_name,
            rom_ver=options.rom_ver,
            output_name=output_name,
            erofs_format=options.erofs_format,
            sign_avb=options.sign_avb,
            avb_key=options.avb_key,
            compress_zip=options.compress,
        )
        record = _record(options, work_dir, output_dir, output_name, partition_roots, repacked)
        _upsert_record(record)
        log.set_progress(100)
        log.set_state("done")
        return BuildResult(record, repacked)
    except (
        AdbError,
        DebloatError,
        DownloadError,
        ExtractionError,
        MergeError,
        PatchError,
        RepackError,
        OSError,
    ) as exc:
        raise BuildError(str(exc)) from exc
    finally:
        if download_result is not None and download_result.downloaded and not options.keep_download:
            remove_download(download_result)


def rebuild(name: str, *, compress: bool | None = None, logger: BuildLogger | None = None) -> BuildResult:
    name = safe_name(name, "build name")
    records = _read_records()
    record = next((item for item in reversed(records) if item.get("name") == name), None)
    if record is None:
        raise BuildError(f"no build named {name!r} in {STATE_PATH}")
    partition_roots = {
        key: Path(value)
        for key, value in dict(record.get("partition_roots", {})).items()
    }
    if not partition_roots:
        raise BuildError("build record has no prepared partition trees")
    options = BuildOptions(
        name=name,
        source=str(record.get("source", "")),
        target_vndk=str(record.get("target_vndk", "all")),
        debloat=str(record.get("debloat", "none")),
        fs=str(record.get("fs", "ext4")),
        sparse=bool(record.get("sparse", False)),
        keep_img=bool(record.get("keep_img", True)),
        compress_level=int(record.get("compress_level", 6)),
        rom_name=str(record.get("rom_name")) if record.get("rom_name") else None,
        rom_ver=str(record.get("rom_ver")) if record.get("rom_ver") else None,
        rom_type=str(record.get("rom_type", "auto")),
        add=str(record.get("add", "")),
        no_merge=bool(record.get("no_merge", False)),
        sign_avb=bool(record.get("sign_avb", True)),
        avb_key=str(record.get("avb_key")) if record.get("avb_key") else None,
        compress=bool(record.get("compress", True)) if compress is None else compress,
        output_root=str(Path(record.get("output_dir", "out")).parent),
        work_root=str(Path(record.get("work_dir", "tmp")).parent),
        erofs_format=str(record.get("erofs_format")) if record.get("erofs_format") else None,
    )
    output_dir = Path(str(record.get("output_dir", "out"))).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    log = logger or BuildLogger()
    log.set_progress(85)
    log.set_state("image")
    repacked = repack_build(
        partition_roots,
        output_dir,
        fs=options.fs,
        sparse=options.sparse,
        keep_img=options.keep_img,
        compress_level=options.compress_level,
        rom_name=options.rom_name,
        rom_ver=options.rom_ver,
        output_name=str(record.get("output_name", name)),
        erofs_format=options.erofs_format,
        sign_avb=options.sign_avb,
        avb_key=options.avb_key,
        compress_zip=options.compress,
    )
    updated = _record(
        options,
        Path(str(record.get("work_dir", "tmp"))),
        output_dir,
        str(record.get("output_name", name)),
        partition_roots,
        repacked,
    )
    _upsert_record(updated)
    log.set_progress(100)
    log.set_state("done")
    return BuildResult(updated, repacked)


def list_builds() -> list[dict[str, object]]:
    return _read_records()


def clean_builds(*, confirm: bool = False) -> None:
    if not confirm:
        raise BuildError("clean requires confirmation")
    for path in (Path("tmp"), Path("out")):
        if path.is_dir():
            shutil.rmtree(path)
