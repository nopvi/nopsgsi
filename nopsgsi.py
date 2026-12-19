#!/usr/bin/env python3
"""OEM firmware to Project Treble GSI porting CLI."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from modules.debloat import DebloatError, debloat_tree
from modules.downloader import DownloadError, download_input, remove_download
from modules.extractor import ExtractionError, extract_firmware
from modules.merger import MergeError, merge_partitions
from modules.patcher import PatchError, apply_patches, available_local_vndk
from modules.repacker import RepackError, repack_system


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nopsgsi",
        description="Convert OEM firmware or a GSI archive into a Project Treble system image.",
    )
    parser.add_argument("-i", "--input", help="local firmware path or http(s) URL")
    parser.add_argument("--url", help="firmware or GSI URL")
    parser.add_argument("--work-dir", default="work", help="working directory")
    parser.add_argument("--output-dir", default="output", help="image and zip output directory")
    parser.add_argument("--keep-download", action="store_true", help="keep a downloaded source file")
    parser.add_argument("--target-vndk", default="all", help="all or a comma separated list from v29 to v37")
    parser.add_argument("--debloat", choices=("none", "light", "aggressive"), default="none")
    parser.add_argument("--fs", choices=("ext4", "erofs"), default="ext4")
    parser.add_argument("--sparse", action="store_true", help="write an Android sparse image")
    parser.add_argument("--keep-img", action="store_true", help="keep the image beside the zip")
    parser.add_argument("--compress-level", type=int, default=6, help="zip and EROFS compression level, 0-9")
    parser.add_argument("--rom-name", help="override the output ROM name")
    parser.add_argument("--rom-ver", help="override the output Android version")
    parser.add_argument("--extract-only", action="store_true", help="stop after firmware extraction")
    parser.add_argument("--merge-only", action="store_true", help="stop after SAR partition merging")
    return parser


def _input_value(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str:
    if args.input and args.url:
        parser.error("use either --input or --url, not both")
    value = args.input or args.url
    if not value:
        parser.error("an input path or URL is required")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    source = _input_value(args, parser)
    download_result = None
    try:
        download_result = download_input(source, args.work_dir)
        extracted = extract_firmware(download_result.path, args.work_dir)
        print(f"extracted: {extracted.root}")
        if args.extract_only:
            return 0
        merged = merge_partitions(extracted.root, args.work_dir)
        print(f"merged: {merged.root}")
        if args.merge_only:
            return 0
        local_vndk = available_local_vndk()
        detected = ",".join(f"v{version}" for version in local_vndk) or "none"
        print(f"local VNDK APEX: {detected}")
        patch_result = apply_patches(merged.root, args.target_vndk)
        print(f"patched: {len(patch_result.changed_files)} files, {len(patch_result.copied_apex)} VNDK APEX")
        debloat_result = debloat_tree(merged.root, args.debloat)
        if debloat_result.removed:
            print(f"debloated: {len(debloat_result.removed)} paths")
        repacked = repack_system(
            merged.root,
            args.output_dir,
            args.fs,
            args.sparse,
            args.keep_img,
            args.compress_level,
            args.rom_name,
            args.rom_ver,
        )
        print(f"zip: {repacked.zip_path}")
        if repacked.image:
            print(f"image: {repacked.image}")
        print(f"sha256: {repacked.sha256}")
        return 0
    except (DownloadError, ExtractionError, MergeError, PatchError, DebloatError, RepackError) as exc:
        print(f"nopsgsi: {exc}", file=sys.stderr)
        return 2
    finally:
        if download_result is not None and not args.keep_download:
            remove_download(download_result)


if __name__ == "__main__":
    raise SystemExit(main())
