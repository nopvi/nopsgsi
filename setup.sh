#!/usr/bin/env bash

set -u

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="$(command -v sudo || true)"
    if [ -z "$SUDO" ]; then
        printf '%s\n' 'Run setup.sh as root or install sudo.' >&2
        exit 1
    fi
fi

if command -v pacman >/dev/null 2>&1; then
    $SUDO pacman -Sy --needed aria2 curl e2fsprogs erofs-utils p7zip unzip tar lz4 brotli xz openssl zip git-lfs android-tools zstd
    if command -v python3 >/dev/null 2>&1 && python3 -m pip --version >/dev/null 2>&1; then
        python3 -m pip install --user gdown || true
    fi
elif command -v apt-get >/dev/null 2>&1; then
    $SUDO apt-get update
    $SUDO apt-get install -y aria2 curl e2fsprogs erofs-utils p7zip-full unzip tar lz4 brotli xz-utils openssl zip git-lfs android-sdk-libsparse-utils zstd python3-pip
    python3 -m pip install --user gdown || true
else
    printf '%s\n' 'Install aria2, curl, e2fsprogs, erofs-utils, p7zip, lz4, brotli, xz, openssl, zip, git-lfs, and Android sparse tools with the system package manager.' >&2
fi

chmod +x nopsgsi.py urltogsi.py scripts/fetch_vndk_apex.py
