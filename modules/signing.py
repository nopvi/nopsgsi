"""Sign and verify Android images with bundled AOSP AVB tooling."""

from __future__ import annotations

import re
import subprocess
import sys
import os
from pathlib import Path

from tools.bin_helper import get_tool


class SigningError(RuntimeError):
    pass


REPO_ROOT = Path(__file__).resolve().parents[1]
AVB_TOOL = REPO_ROOT / "tools" / "avb" / "avbtool.py"
TEST_KEY = REPO_ROOT / "tools" / "avb" / "testkey_rsa2048.pem"


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def _algorithm(key: Path) -> str:
    openssl = get_tool("openssl")
    if not openssl:
        raise SigningError("openssl is required for AVB signing")
    result = _run([openssl, "rsa", "-in", str(key), "-text", "-noout"])
    if result.returncode:
        result = _run([openssl, "pkey", "-in", str(key), "-text", "-noout"])
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SigningError(f"invalid AVB RSA key: {detail}")
    match = re.search(r"Private-Key:\s*\((\d+) bit", result.stdout)
    if not match or int(match.group(1)) not in {2048, 4096, 8192}:
        raise SigningError("AVB requires a 2048, 4096 or 8192-bit RSA key")
    return f"SHA256_RSA{match.group(1)}"


def sign_image(
    image: str | Path,
    *,
    partition_name: str = "system",
    key: str | Path | None = None,
) -> None:
    """Add and verify an AVB hashtree footer on an image in place."""
    image_path = Path(image).expanduser().resolve()
    key_path = Path(key).expanduser().resolve() if key else TEST_KEY
    if not AVB_TOOL.is_file():
        raise SigningError(f"bundled AVB tool is missing: {AVB_TOOL}")
    if not key_path.is_file():
        raise SigningError(f"AVB key does not exist: {key_path}")
    algorithm = _algorithm(key_path)
    command = [
        sys.executable,
        str(AVB_TOOL),
        "add_hashtree_footer",
        "--image",
        str(image_path),
        "--partition_name",
        partition_name,
        "--partition_size",
        "0",
        "--algorithm",
        algorithm,
        "--key",
        str(key_path),
        "--hash_algorithm",
        "sha256",
        "--do_not_generate_fec",
    ]
    result = _run(command)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SigningError(f"AVB signing failed: {detail}")
    verify_alias = image_path.parent / f"{partition_name}.img"
    created_alias = verify_alias != image_path and not verify_alias.exists()
    if created_alias:
        os.symlink(image_path.name, verify_alias)
    try:
        result = _run(
            [
                sys.executable,
                str(AVB_TOOL),
                "verify_image",
                "--image",
                str(image_path),
                "--key",
                str(key_path),
            ]
        )
    finally:
        if created_alias:
            verify_alias.unlink(missing_ok=True)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SigningError(f"AVB verification failed: {detail}")
