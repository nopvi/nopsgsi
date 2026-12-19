# nopsgsi

`nopsgsi` converts OEM firmware and GSI archives into a Project Treble system image. It is written in Python 3 and Bash and uses local system utilities for filesystem and dynamic partition work.

## Install

```bash
./setup.sh
# or, on supported desktop distributions:
python3 setup_host.py
```

The setup script installs `aria2`, `curl`, Android sparse tools, `lpunpack`, `lpmake`, `simg2img`, ext4 and EROFS tools, archive tools, compression tools, OpenSSL, `zip`, and Git LFS where the package manager provides them. Google Drive support uses `gdown` when it is available.

## Usage

Use a local file or a URL with the one-shot command:

```bash
python3 nopsgsi.py -i firmware.zip
python3 nopsgsi.py --url 'https://example.invalid/firmware.zip' --fs ext4 --sparse
python3 urltogsi.py 'https://example.invalid/firmware.zip' --debloat light --keep-img
```

For named builds with persistent work trees and rebuild support:

```bash
python3 cli.py build myrom firmware.zip --compress
python3 cli.py build myrom 'https://example.invalid/firmware.zip' --format lz4hc --compress
python3 cli.py rebuild myrom --compress
python3 cli.py list
python3 cli.py clean --yes
```

Build trees are stored under `tmp/<name>/` and output files under `out/<name>/`. Named builds use the AOSP AVB test key by default; pass `--no-avb` to create an unsigned image or `--avb-key` to provide an RSA private key.

The default pipeline downloads into `work/downloads/`, extracts the input, merges SAR partitions, applies the boot and VNDK patches, runs the selected debloat mode, and writes a zip into `output/`. Downloaded files are removed after a successful or failed run unless `--keep-download` is set.

Useful options:

```text
--target-vndk all|29,30,...,37
--debloat none|light|aggressive
--fs ext4|erofs
--sparse
--keep-img
--compress-level 0-9
--rom-name NAME --rom-ver VERSION
--extract-only
--merge-only
```

The output names are `<ROM>_<ANDROID_VERSION>_NOPSGSI-AB.img` and `.zip`. The zip contains `INFO.txt` with the SHA256 and fastboot commands.

## Modules

- `modules/downloader.py` handles direct HTTP(S), Google Drive, MediaFire, Pixeldrain, GoFile, SourceForge, OneDrive, Dropbox, and Mega links.
- `modules/extractor.py` handles PAC, payload, OFP/OZIP, Samsung tar, dat.br, dynamic partition, ext4, and EROFS inputs.
- `modules/merger.py` creates a system-as-root tree and keeps file metadata, symlinks, xattrs, file contexts, and fs config data where the host permits it.
- `modules/patcher.py` applies VINTF, init, fstab, SELinux, build property, and VNDK compatibility changes.
- `modules/debloat.py` uses a protected whitelist for light and aggressive removal modes.
- `modules/repacker.py` creates ext4 or EROFS images, Android sparse images, and flashable zip files.

VNDK APEX packages are tracked only when valid local files are available. To search the workspace, home directory, `/tmp`, and `/content` and update the manifest:

```bash
python3 scripts/fetch_vndk_apex.py --configure-lfs
```

## Credits

- [MysticGSI](https://github.com/MysticGSI/mysticgsi) — reference for the named build lifecycle, firmware extraction, partition handling, patching, and image workflow.
- [Dai-doz/ProjectDozG-Tools](https://github.com/Dai-doz/ProjectDozG-Tools) — VNDK APEX files for v29–v34.
- [ponces/treble_aosp](https://github.com/ponces/treble_aosp) and Google AOSP GSI images — VNDK source images.
- [Android Open Source Project (AOSP)](https://android.googlesource.com/platform/external/avb/) — `lpunpack`, `simg2img`, `img2simg`, and the bundled AVB tooling.
- `pacextractor` — Unisoc `.pac` firmware extraction.
- `payload-dumper-go` — A/B OTA `payload.bin` extraction.
- `erofs-utils` — `mkfs.erofs` and `fsck.erofs`.
- `e2fsprogs` — `mkfs.ext4` and `debugfs`.
- `brotli`, `lz4`, `xz`, `zstd`, `p7zip`, `tar`, `unzip`, `zip`, and `openssl` — archive and compression support.
- `aria2`, `curl`, and `gdown` — downloads.
- Git LFS — large APEX file storage.
- Author and maintainer: `nopvi` (`anothernop`).

## Development

Run the focused regression tests with:

```bash
python3 -m unittest discover -s tests -v
```

## Firmware link test

[Motorola LAMY RETUS Android 16 firmware](https://mirrors.lolinet.com/firmware/lenomola/2026/lamy/official/RETUS/XT2619-1_LAMY_RETUS_16_W2WDS36.68-32-4-1-7_subsidy-DEFAULT_regulatory-DEFAULT_cid50_CFC.xml.zip)
