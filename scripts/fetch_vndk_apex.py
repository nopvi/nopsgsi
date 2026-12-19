"""Find local VNDK APEX packages and sync the repository manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


LIMIT = 95 * 1024 * 1024


def _roots() -> list[Path]:
    result = [Path.cwd(), Path.home(), Path("/tmp"), Path("/content")]
    seen: set[Path] = set()
    output = []
    for root in result:
        if not root.exists():
            continue
        resolved = root.resolve()
        if resolved not in seen:
            seen.add(resolved)
            output.append(resolved)
    return output


def _find(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        for directory, directories, files in os.walk(root, followlinks=False):
            directories[:] = [item for item in directories if item not in {".git", "node_modules", "proc", "sys"}]
            for filename in files:
                if not filename.startswith("com.android.vndk") or not filename.endswith(".apex"):
                    continue
                path = Path(directory) / filename
                try:
                    resolved = path.resolve()
                    if resolved in seen or not path.is_file() or path.stat().st_size == 0:
                        continue
                    seen.add(resolved)
                    found.append(path)
                except OSError:
                    continue
    return found


def _valid(path: Path) -> bool:
    try:
        return zipfile.is_zipfile(path)
    except (OSError, zipfile.BadZipFile):
        return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_unique(files: list[Path], destination: Path) -> list[dict[str, object]]:
    destination.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []
    hashes: set[str] = set()
    names: set[str] = set()
    for source in files:
        if not _valid(source):
            continue
        digest = _sha256(source)
        if digest in hashes:
            continue
        hashes.add(digest)
        name = source.name
        if name in names or (destination / name).exists() and _sha256(destination / name) != digest:
            name = f"{source.stem}-{digest[:8]}{source.suffix}"
        names.add(name)
        target = destination / name
        if not target.exists():
            shutil.copy2(source, target)
        records.append({"filename": name, "size": target.stat().st_size, "sha256": digest})
        print(f"{source}\t{target.stat().st_size}\t{digest}")
    return records


def _sync_manifest(path: Path, records: list[dict[str, object]]) -> None:
    records.sort(key=lambda item: str(item["filename"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": 1, "files": records}, indent=2) + "\n")


def _configure_lfs(destination: Path, records: list[dict[str, object]]) -> None:
    if not any(int(item["size"]) > LIMIT for item in records):
        return
    if not shutil.which("git"):
        print("git is required to configure Git LFS", file=sys.stderr)
        return
    subprocess.run(["git", "lfs", "install"], check=False)
    subprocess.run(["git", "lfs", "track", str(destination / "*.apex")], check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Find local VNDK APEX packages")
    parser.add_argument("--destination", default="apex/vndk")
    parser.add_argument("--manifest", default="apex/vndk/manifest.json")
    parser.add_argument("--configure-lfs", action="store_true")
    args = parser.parse_args(argv)
    destination = Path(args.destination).expanduser().resolve()
    files = _find(_roots())
    records = _copy_unique(files, destination)
    _sync_manifest(Path(args.manifest).expanduser().resolve(), records)
    if args.configure_lfs:
        _configure_lfs(destination, records)
    print(f"valid APEX files: {len(records)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
