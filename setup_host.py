#!/usr/bin/env python3
"""Install host packages used by the nopsgsi build pipeline."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys


PACKAGE_SETS = {
    "debian": [
        "aria2", "curl", "e2fsprogs", "erofs-utils", "p7zip-full",
        "unzip", "tar", "lz4", "brotli", "xz-utils", "openssl", "zip",
        "git-lfs", "android-sdk-libsparse-utils", "zstd",
    ],
    "arch": [
        "aria2", "curl", "e2fsprogs", "erofs-utils", "p7zip", "unzip",
        "tar", "lz4", "brotli", "xz", "openssl", "zip", "git-lfs",
        "android-tools", "zstd",
    ],
    "fedora": [
        "aria2", "curl", "e2fsprogs", "erofs-utils", "p7zip", "unzip",
        "tar", "lz4", "brotli", "xz", "openssl", "zip", "git-lfs", "zstd",
    ],
}


def _root_command(command: list[str]) -> list[str]:
    if os.geteuid() == 0:
        return command
    sudo = shutil.which("sudo") or shutil.which("doas")
    if not sudo:
        raise RuntimeError("sudo or doas is required to install host packages")
    return [sudo, *command]


def _linux_id() -> str:
    values = {}
    with open("/etc/os-release", encoding="utf-8") as stream:
        for line in stream:
            key, separator, value = line.strip().partition("=")
            if separator:
                values[key] = value.strip('"\'')
    identifiers = {values.get("ID", ""), *values.get("ID_LIKE", "").split()}
    if identifiers & {"debian", "ubuntu"}:
        return "debian"
    if "arch" in identifiers:
        return "arch"
    if "fedora" in identifiers:
        return "fedora"
    raise RuntimeError(f"unsupported Linux distribution: {values.get('ID', 'unknown')}")


def install() -> None:
    system = platform.system()
    if system == "Linux":
        distro = _linux_id()
        packages = PACKAGE_SETS[distro]
        if distro == "debian":
            subprocess.run(_root_command(["apt-get", "update"]), check=True)
            command = ["apt-get", "install", "-y", *packages]
        elif distro == "arch":
            command = ["pacman", "-Syu", "--needed", *packages]
        else:
            command = ["dnf", "install", "-y", *packages]
        subprocess.run(_root_command(command), check=True)
    elif system == "Darwin":
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError("Homebrew is required on macOS: https://brew.sh")
        subprocess.run(
            [
                brew,
                "install",
                "aria2", "curl", "e2fsprogs", "erofs-utils", "p7zip",
                "lz4", "brotli", "xz", "openssl", "git-lfs",
            ],
            check=True,
        )
    elif system == "Windows":
        winget = shutil.which("winget")
        if not winget:
            raise RuntimeError("winget is required on Windows")
        for package in ("Python.Python.3", "Git.Git", "7zip.7zip", "aria2.aria2"):
            subprocess.run([winget, "install", "--exact", "--id", package], check=True)
    else:
        raise RuntimeError(f"unsupported operating system: {system}")


def check() -> int:
    names = (
        "aria2c", "curl", "debugfs", "fsck.erofs", "mkfs.erofs",
        "mkfs.ext4", "simg2img", "img2simg", "7z", "lz4", "brotli",
        "xz", "zstd", "openssl", "zip",
    )
    missing = [name for name in names if not shutil.which(name)]
    if missing:
        print("missing: " + ", ".join(missing))
        return 1
    print("host tools available")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or check nopsgsi host tools")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.check:
            return check()
        install()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"setup_host: {exc}", file=sys.stderr)
        return 1
    print("host setup complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
