#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import shutil
import signal
import sys
from pathlib import Path

from modules.common import NopsgsiError
from modules.debloat import debloat_system
from modules.extractor import extract_input, materialize_partitions
from modules.merger import generate_metadata, merge_partitions
from modules.patcher import patch_system
from modules.repacker import repack_system

LOG = logging.getLogger("nopsgsi")
STAGES = ("extract", "merge", "patch", "repack")
_TEMP_DIRS: list[Path] = []


def _cleanup() -> None:
    if os.environ.get("NOPSGSI_KEEP_TEMP") == "1":
        return
    for path in _TEMP_DIRS:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)


def _signal_handler(signum, _frame) -> None:
    LOG.error("Interrupted by signal %s", signum)
    _cleanup()
    raise SystemExit(128 + signum)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nopsgsi.py",
        description="Extract OEM firmware, merge Treble partitions and build a standalone GSI image.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-i", "--input", type=Path, help="firmware archive, payload.bin, super image, or partition tree")
    parser.add_argument("-w", "--work-dir", type=Path, default=Path("work"), help="resumable working directory")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("out"))
    parser.add_argument("--fs", choices=("ext4", "erofs"), default="ext4")
    parser.add_argument("--sparse", action="store_true", help="write Android sparse image format")
    parser.add_argument("--target-vndk", default="all", help="all, one version (29-37), or comma-separated versions")
    parser.add_argument("--debloat", choices=("none", "light", "aggressive"), default="light")
    parser.add_argument("--rom-name", help="override output ROM name")
    parser.add_argument("--rom-ver", help="override Android version in output name")
    parser.add_argument("--compress-level", type=int, default=6, choices=range(10))
    parser.add_argument("--keep-img", action="store_true", help="retain the image after the ZIP passes verification")
    parser.add_argument("--resume", action="store_true", help="reuse completed stages in the work directory")
    parser.add_argument("--resume-from", choices=STAGES, help="start from an existing intermediate stage")
    parser.add_argument("--keep-work", action="store_true", help="keep work files on interruption and at exit")
    parser.add_argument("--no-patch", action="store_true", help="merge and repack without compatibility patches")
    parser.add_argument("--log-level", choices=("debug", "info", "warning", "error"), default="info")
    return parser


def _done(work_dir: Path, stage: str) -> Path:
    return work_dir / ".stages" / f"{stage}.json"


def _mark_done(work_dir: Path, stage: str, details: dict | None = None) -> None:
    marker = _done(work_dir, stage)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"stage": stage, "details": details or {}}, indent=2) + "\n")


def _completed(work_dir: Path, stage: str, require_image: bool = False) -> bool:
    marker = _done(work_dir, stage)
    if not marker.is_file():
        return False
    try:
        state = json.loads(marker.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if stage == "extract":
        partitions = work_dir / "partitions"
        return partitions.is_dir() and any((partitions / name).is_dir()
                                           for name in ("system", "system_a", "system_b"))
    if stage in {"merge", "patch"}:
        return (work_dir / "system").is_dir()
    if stage == "repack":
        archive = state.get("details", {}).get("zip")
        image = state.get("details", {}).get("image")
        return bool(archive and Path(archive).is_file() and
                    (not require_image or (image and Path(image).is_file())))
    return False


def _start_index(args) -> int:
    if args.resume_from:
        return STAGES.index(args.resume_from)
    return 0


def run_pipeline(args) -> int:
    work_dir = args.work_dir.resolve()
    output_dir = args.output_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    if args.keep_work:
        os.environ["NOPSGSI_KEEP_TEMP"] = "1"
    start = _start_index(args)

    if not args.input and not args.resume_from and not (args.resume and _completed(work_dir, "extract")):
        raise NopsgsiError("--input is required unless --resume-from is used")
    if args.input:
        input_path = args.input.resolve()
        if not input_path.exists():
            raise NopsgsiError(f"Input not found: {input_path}")
    else:
        input_path = None

    if start <= 0:
        if not (args.resume and _completed(work_dir, "extract")):
            if input_path is None:
                raise NopsgsiError("Extraction needs --input")
            for name in ("extracted", "partitions", "system", "metadata", ".stages"):
                path = work_dir / name
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.exists():
                    path.unlink()
            LOG.info("Extracting firmware %s", input_path)
            images = extract_input(input_path, work_dir)
            partitions = materialize_partitions(images, work_dir)
            _mark_done(work_dir, "extract", {"images": [str(p) for p in images],
                                             "partitions": sorted(partitions)})
        else:
            LOG.info("Reusing completed extraction")

    if start <= 1:
        if not (args.resume and _completed(work_dir, "merge")):
            partitions_root = work_dir / "partitions"
            partitions = {path.name: path for path in partitions_root.iterdir() if path.is_dir()} if partitions_root.exists() else {}
            merged = merge_partitions(partitions, work_dir)
            _mark_done(work_dir, "merge", {"system_tree": str(merged)})
        else:
            LOG.info("Reusing completed merge")

    if start <= 2:
        if not (args.resume and _completed(work_dir, "patch")):
            merged = work_dir / "system"
            if args.no_patch:
                LOG.info("Compatibility patch stage skipped by request")
                versions = []
            else:
                versions = patch_system(merged, args.target_vndk)
            if args.debloat != "none":
                removed = debloat_system(merged, args.debloat)
                LOG.info("Debloated %d paths", len(removed))
            generate_metadata(merged, work_dir / "metadata" / "file_contexts",
                              work_dir / "metadata" / "fs_config")
            _mark_done(work_dir, "patch", {"vndk_versions": versions})
        else:
            LOG.info("Reusing completed patch stage")

    if start <= 3:
        if not (args.resume and _completed(work_dir, "repack", require_image=args.keep_img)):
            image, archive = repack_system(
                work_dir / "system", output_dir, filesystem=args.fs, sparse=args.sparse,
                compress_level=args.compress_level, keep_img=args.keep_img,
                rom_name=args.rom_name, rom_version=args.rom_ver,
                file_contexts=work_dir / "metadata" / "file_contexts",
                fs_config=work_dir / "metadata" / "fs_config",
            )
            _mark_done(work_dir, "repack", {"image": str(image), "zip": str(archive)})
        else:
            LOG.info("Reusing completed repack")
    LOG.info("nopsgsi pipeline complete; output directory: %s", output_dir)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper()),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    atexit.register(_cleanup)
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _signal_handler)
    try:
        return run_pipeline(args)
    except (NopsgsiError, OSError, ValueError, json.JSONDecodeError) as exc:
        LOG.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
