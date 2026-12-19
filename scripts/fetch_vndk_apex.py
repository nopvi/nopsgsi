#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APEX_DIR = ROOT / "apex" / "vndk"
MANIFEST = APEX_DIR / "manifest.json"


def digest(path: Path) -> tuple[str, int]:
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
            size += len(block)
    return sha.hexdigest(), size


def is_apex(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            files = set(archive.namelist())
            return ("apex_manifest.pb" in files and "apex_payload.img" in files and
                    archive.getinfo("apex_manifest.pb").file_size > 0 and
                    archive.getinfo("apex_payload.img").file_size > 0 and
                    archive.testzip() is None)
    except (OSError, zipfile.BadZipFile):
        return False


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "nopsgsi/1.0"})
    with urllib.request.urlopen(request, timeout=90) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output)


def populate(source_dir: Path | None, fetch: bool, require_all: bool,
             url_template: str | None = None) -> int:
    APEX_DIR.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST.read_text())
    missing = []
    for entry in manifest["apexes"]:
        version = int(entry["version"])
        filename = f"com.android.vndk.v{version}.apex"
        target = APEX_DIR / filename
        if not target.is_file() and source_dir:
            candidate = source_dir / filename
            if candidate.is_file():
                shutil.copy2(candidate, target)
        url = entry.get("url") or (url_template.format(version=version) if url_template else None)
        if not target.is_file() and fetch and url:
            with tempfile.NamedTemporaryFile(prefix="nopsgsi-apex-", dir=APEX_DIR,
                                             delete=False) as temporary:
                temporary_path = Path(temporary.name)
            try:
                download(url, temporary_path)
                if not is_apex(temporary_path):
                    raise ValueError(f"Downloaded file is not a valid APEX: v{version}")
                temporary_path.replace(target)
            finally:
                temporary_path.unlink(missing_ok=True)
        if target.is_file() and not is_apex(target):
            raise ValueError(f"Invalid VNDK APEX: {target}")
        if target.is_file():
            checksum, size = digest(target)
            entry.update({"filename": filename, "sha256": checksum, "size_bytes": size,
                          "size_mb": round(size / (1024 * 1024), 3), "available": True})
            print(f"{filename}: {size / (1024 * 1024):.3f} MB SHA256 {checksum}")
        else:
            entry.update({"filename": filename, "sha256": None, "size_bytes": None,
                          "size_mb": None, "available": False})
            missing.append(filename)
            print(f"{filename}: missing")
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
    if missing and require_all:
        print("Missing: " + ", ".join(missing), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Populate and hash local VNDK APEX payloads.")
    parser.add_argument("--source-dir", type=Path,
                        help="copy official APEX files from this directory")
    parser.add_argument("--fetch", action="store_true",
                        help="download entries with an explicit HTTPS URL in the manifest")
    parser.add_argument("--url-template", help="download URL containing {version}, when --fetch is set")
    parser.add_argument("--require-all", action="store_true",
                        help="return an error if any v29-v37 file is unavailable")
    args = parser.parse_args()
    try:
        return populate(args.source_dir, args.fetch, args.require_all, args.url_template)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"fetch_vndk_apex: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
