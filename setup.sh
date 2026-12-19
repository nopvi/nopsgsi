#!/usr/bin/env bash
set -Eeuo pipefail

trap 'status=$?; if (( status != 0 )); then printf "setup failed at line %s (exit %s)\n" "$LINENO" "$status" >&2; fi; exit "$status"' ERR

if [[ $EUID -ne 0 ]]; then
    printf 'Run setup.sh with sudo/root to install system packages.\n' >&2
    exit 1
fi

case "$( . /etc/os-release; printf '%s' "${ID:-}")" in
    arch|cachyos|manjaro)
        pacman -Sy --needed --noconfirm \
            python android-tools e2fsprogs erofs-utils 7zip unzip tar lz4 brotli xz \
            zstd openssl zip curl
        ;;
    debian|ubuntu|linuxmint|pop)
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y \
            python3 android-sdk-libsparse-utils android-sdk-platform-tools android-libext4-utils \
            e2fsprogs erofs-utils p7zip-full unzip tar \
            lz4 brotli xz-utils zstd openssl zip curl
        ;;
    *)
        printf 'Unsupported distribution. Install the packages listed in README.md.\n' >&2
        exit 2
        ;;
esac

missing=()
for tool in python3 lpunpack lpmake simg2img img2simg mkfs.ext4 e2fsdroid mkfs.erofs \
            fsck.erofs debugfs unzip tar lz4 brotli xz zstd openssl zip; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
command -v 7z >/dev/null 2>&1 || command -v 7zz >/dev/null 2>&1 || missing+=("7z/7zz")
if ((${#missing[@]})); then
    printf 'These tools are still missing: %s\n' "${missing[*]}" >&2
    printf 'Install Android image utilities from your distribution or Android platform build tools.\n' >&2
    exit 1
fi
printf 'nopsgsi system dependencies are available.\n'
