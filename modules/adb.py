"""Configure ADB authentication files in a staged system tree."""

from __future__ import annotations

import base64
import binascii
import struct
from pathlib import Path


class AdbError(ValueError):
    pass


_KEY_FORMAT = struct.Struct("<II256s256sI")


def read_public_key(path: str | Path) -> bytes:
    raw = Path(path).expanduser().read_bytes()
    lines = raw.strip().splitlines()
    if len(raw) > 4096 or len(lines) != 1:
        raise AdbError("expected one adbkey.pub public key")
    token = lines[0].split(maxsplit=1)[0]
    try:
        words, _, modulus, _, exponent = _KEY_FORMAT.unpack(
            base64.b64decode(token, validate=True)
        )
    except (binascii.Error, struct.error):
        raise AdbError("invalid adbkey.pub public key") from None
    if words != 64 or not modulus[0] & 1 or exponent < 3 or not exponent & 1:
        raise AdbError("invalid adbkey.pub public key")
    return token + b"\n"


def _set_property(path: Path, key: str, value: str) -> None:
    lines = path.read_text(errors="replace").splitlines()
    lines = [line for line in lines if line.split("=", 1)[0].strip() != key]
    lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n")


def configure_adb(
    root: str | Path,
    *,
    public_key: str | Path | None = None,
    insecure: bool = False,
) -> None:
    if public_key and insecure:
        raise AdbError("--adb-pubkey cannot be combined with --adb-insecure")
    image_root = Path(root).expanduser().resolve()
    if public_key:
        target = image_root / "adb_keys"
        if target.is_symlink():
            target.unlink()
        target.write_bytes(read_public_key(public_key))
        target.chmod(0o644)
    if public_key or insecure:
        props = [
            image_root / "product" / "etc" / "build.prop",
            image_root / "system" / "product" / "etc" / "build.prop",
            image_root / "system" / "build.prop",
            image_root / "build.prop",
        ]
        property_file = next((path for path in props if path.is_file()), None)
        if property_file is None:
            raise AdbError("could not find a build.prop for ADB configuration")
        _set_property(property_file, "ro.adb.secure", "0" if insecure else "1")
