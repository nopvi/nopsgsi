# nopsgsi

`nopsgsi.py` extracts Android firmware and partition images, merges SAR and dynamic partitions into a system tree, applies cross-vendor compatibility cleanup, and builds an ext4 or EROFS image plus a verified ZIP.

The toolkit uses Python 3 and system image/archive utilities. It does not include or use code from third-party GSI porting projects. Run `sudo ./setup.sh` on Debian/Ubuntu or Arch/CachyOS to install packaged dependencies. Stock Ubuntu 24.04 packages provide `simg2img` and `img2simg`, but do not provide `lpunpack`, `lpmake`, or `e2fsdroid`; setup reports those missing tools, which must be installed from a local Android platform build before processing dynamic images or repacking ext4.

## Usage

```bash
python3 nopsgsi.py --input firmware.zip --work-dir work --output-dir out
python3 nopsgsi.py --input super.img --fs erofs --sparse --debloat light
python3 nopsgsi.py --input payload.bin --target-vndk 33 --rom-name MyROM --rom-ver 14
python3 nopsgsi.py --resume --work-dir work --output-dir out --keep-img
python3 nopsgsi.py --resume-from patch --work-dir work --output-dir out
```

The default image name is `<ROM>_<Android-version>_NOPSGSI-AB.img`; the corresponding ZIP contains the image and `INFO.txt`. By default the image is removed after ZIP verification. `--keep-img` retains it. `--resume` reuses completed stage markers in the work directory; `--resume-from` starts from an existing intermediate tree.

For `.ofp`/`.ozip` variants encrypted with an OEM key, supply a decrypted archive or raw partition image, or set `NOPSGSI_OFP_AES_KEY` / `NOPSGSI_OZIP_AES_KEY` and the corresponding `_AES_IV` variables to hexadecimal values. Cipher mode and encrypted header length can be set with `_AES_CIPHER` and `_AES_SKIP`. Delta OTA payloads with source-dependent operations need a full payload or source partition; raw, bzip2, xz, and zstd replace operations are handled directly.

## VNDK APEX files

The repository tracks the manifest and helper, but does not ship fabricated or unverified APEX binaries. Place authorized arm64 VNDK APEX files in `apex/vndk/` and run:

```bash
python3 scripts/fetch_vndk_apex.py --source-dir /path/to/official/apexes --require-all
```

The helper validates the APEX ZIP structure and updates exact byte sizes and SHA256 hashes. `--target-vndk all` injects every valid local version; a specific request such as `--target-vndk 33` fails when that version is unavailable. Existing platform SELinux mapping CIL files are retained; missing mappings are reported instead of replaced with empty policy files.

| Android | SDK | VNDK APEX |
| --- | ---: | ---: |
| 9 | 28 | none |
| 10 | 29 | v29 |
| 11 | 30 | v30 |
| 12 | 31 | v31 |
| 12L | 32 | v32 |
| 13 | 33 | v33 |
| 14 | 34 | v34 |
| 15 | 35 | v35 |
| 16 | 36 | v36 |
| 17 | 37 | v37 |

## Firmware test image

The Motorola XT2605-3 RETBR firmware URL supplied for this project is a 5.25 GB archive. Its ZIP directory can be read with HTTP byte ranges; it contains 24 `super.img_sparsechunk.*` files, `vendor_boot.img`, and the usual Motorola flash metadata. Run the toolkit against a local download with sufficient disk space:

```bash
python3 nopsgsi.py --input XT2605-3_MARVEL_RETBR_17_V1TMS35H.3-45-3-2-9_subsidy-DEFAULT_regulatory-DEFAULT_cid50_CFC.xml.zip
```

## Configuration

`configs/whitelist.json` lists protected platform and telephony components. `configs/blacklist.json` provides conservative light and aggressive app-removal rules. `configs/vndk_matrix.json` maps Android releases to SDK and VNDK versions.
