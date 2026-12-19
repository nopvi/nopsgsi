#!/usr/bin/env python3
"""MysticGSI-style command line entry point for nopsgsi builds."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from modules.build_manager import (
    BuildError,
    BuildLogger,
    BuildOptions,
    build,
    clean_builds,
    list_builds,
    rebuild,
    safe_name,
)
from modules.buildlock import hold


def _add_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-firmware", metavar="PATH")
    parser.add_argument("--type", dest="rom_type", default="auto", metavar="TYPE")
    parser.add_argument("--add", default="", metavar="TAG")
    parser.add_argument("--target-vndk", default="all")
    parser.add_argument("--debloat", choices=("none", "light", "aggressive"), default="light")
    parser.add_argument("--no-debloat", action="store_const", const="none", dest="debloat")
    parser.add_argument("--no-merge", action="store_true")
    parser.add_argument("--fs", choices=("ext4", "erofs"), default="ext4")
    parser.add_argument("--format", choices=("lz4", "lz4hc", "lzma"), dest="erofs_format")
    parser.add_argument("--sparse", action="store_true")
    parser.add_argument("--keep-img", action="store_true")
    parser.add_argument("--compress", action="store_true", help="also create a flashable ZIP")
    parser.add_argument("--compress-level", type=int, default=6, choices=range(10))
    parser.add_argument("--rom-name")
    parser.add_argument("--rom-ver")
    parser.add_argument("--avb-key", metavar="PEM")
    parser.add_argument("--no-avb", action="store_true", help="skip AVB signing")
    parser.add_argument("--adb-pubkey", metavar="PATH")
    parser.add_argument("--adb-insecure", action="store_true")
    parser.add_argument("--keep-download", action="store_true")
    parser.add_argument("--work-dir", default="tmp")
    parser.add_argument("--output-dir", default="out")


def _options(args: argparse.Namespace) -> BuildOptions:
    return BuildOptions(
        name=safe_name(args.name, "build name"),
        source=args.source,
        target_vndk=args.target_vndk,
        debloat=args.debloat,
        fs="erofs" if args.erofs_format else args.fs,
        sparse=args.sparse,
        keep_img=args.keep_img or not args.compress,
        compress_level=args.compress_level,
        rom_name=args.rom_name,
        rom_ver=args.rom_ver,
        rom_type=args.rom_type,
        add=args.add,
        no_merge=args.no_merge,
        avb_key=args.avb_key,
        sign_avb=not args.no_avb,
        adb_pubkey=args.adb_pubkey,
        adb_insecure=args.adb_insecure,
        base_firmware=args.base_firmware,
        compress=args.compress,
        keep_download=args.keep_download,
        work_root=args.work_dir,
        output_root=args.output_dir,
        erofs_format=args.erofs_format,
    )


def _print_result(result) -> None:
    print()
    print(f"build: {result.record['name']}")
    for partition, path in result.repacked.images.items():
        print(f"image ({partition}): {path}")
    if result.repacked.zip_path:
        print(f"zip: {result.repacked.zip_path}")
    print(f"sha256: {result.repacked.sha256}")


def _cmd_build(args: argparse.Namespace) -> int:
    with hold():
        _print_result(build(_options(args), BuildLogger()))
    return 0


def _cmd_rebuild(args: argparse.Namespace) -> int:
    with hold():
        _print_result(rebuild(args.name, compress=True if args.compress else None, logger=BuildLogger()))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    records = list_builds()
    if not records:
        print("no builds recorded in tmp/gsilist.json")
        return 0
    for index, record in enumerate(records):
        print(f"{index}: {record.get('name', '?')}")
        output = record.get("output") or record.get("zip") or ""
        marker = "" if output and Path(output).exists() else "  (missing)"
        print(f"   {output}{marker}")
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    if not args.yes:
        answer = input("remove tmp/ and out/? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            print("aborted")
            return 1
    with hold():
        clean_builds(confirm=True)
    print("cleaned tmp/ and out/")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a Generic System Image from stock firmware.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build", help="build a GSI from a URL or local firmware")
    build_parser.add_argument("name")
    build_parser.add_argument("source")
    _add_build_options(build_parser)
    build_parser.set_defaults(function=_cmd_build)

    rebuild_parser = subparsers.add_parser("rebuild", help="rebuild an earlier prepared image tree")
    rebuild_parser.add_argument("name")
    rebuild_parser.add_argument("--compress", action="store_true")
    rebuild_parser.set_defaults(function=_cmd_rebuild)

    list_parser = subparsers.add_parser("list", help="list recorded builds")
    list_parser.set_defaults(function=_cmd_list)

    clean_parser = subparsers.add_parser("clean", help="remove build work and output")
    clean_parser.add_argument("-y", "--yes", action="store_true")
    clean_parser.set_defaults(function=_cmd_clean)

    args = parser.parse_args(argv)
    try:
        return args.function(args)
    except (BuildError, OSError) as exc:
        print(f"nopsgsi: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
