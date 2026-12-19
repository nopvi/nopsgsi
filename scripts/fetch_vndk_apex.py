"""Find local VNDK APEX packages and sync the repository manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    from tools.bin_helper import get_tool
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.bin_helper import get_tool


LIMIT = 95 * 1024 * 1024
VERSION_PATTERN = re.compile(r"^com\.android\.vndk\.v(2[9]|3[0-7])\.apex$")
PUBLIC_SOURCES = {
    29: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/33/29/apex/com.android.vndk.v29.apex",
        "kind": "apex",
    },
    30: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/33/30/apex/com.android.vndk.v30.apex",
        "kind": "apex",
    },
    31: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/33/31/apex/com.android.vndk.v31.apex",
        "kind": "apex",
    },
    32: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/33/32/apex/com.android.vndk.v32.apex",
        "kind": "apex",
    },
    33: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/34/33/apex/com.android.vndk.v33.apex",
        "kind": "apex",
    },
    34: {
        "url": "https://github.com/Dai-doz/ProjectDozG-Tools/raw/98581773a554d2c6fc2fdf0e8f381074739c1596/prebuilts/pre-apex/vndks/35/34/apex/com.android.vndk.v34.apex",
        "kind": "apex",
    },
    35: {
        "url": "https://github.com/ponces/treble_aosp/releases/download/v2025.05.13/aosp-arm64-ab-vanilla-15.0-20250513.img.xz",
        "kind": "xz",
    },
    36: {
        "url": "https://dl.google.com/developers/android/baklava/images/gsi/aosp_arm64-exp-BP2A.250605.031.A3-13578795-82277143.zip",
        "kind": "zip",
        "sha256": "8227714351abe504eb27920d0e95c1b672722d2b7c9c9610dad2aee768624add",
    },
    37: {
        "url": "https://dl.google.com/developers/android/cinnamonbun/images/gsi/aosp_arm64-exp-CP2A.260605.012-15430684-8e545e1e.zip",
        "kind": "zip",
        "sha256": "8e545e1e1e977c3b43b4e54a3af463f3e7d1c3177b120e772138334e15f48f75",
    },
}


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
                if not VERSION_PATTERN.fullmatch(filename):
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
        if not path.is_file() or path.stat().st_size == 0 or not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
        return "apex_manifest.pb" in names or "apex_payload.img" in names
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
    hashes: set[str] = set()
    for source in files:
        if not _valid(source):
            continue
        digest = _sha256(source)
        if digest in hashes:
            continue
        hashes.add(digest)
        name = source.name
        target = destination / name
        if target.resolve() == source.resolve():
            continue
        if not target.exists() or not _valid(target):
            shutil.copy2(source, target)
        print(f"{source}\t{target.stat().st_size}\t{digest}")
    return _manifest_records(destination)


def _manifest_records(destination: Path) -> list[dict[str, object]]:
    records = []
    for path in sorted(destination.glob("com.android.vndk.v*.apex")):
        if not VERSION_PATTERN.fullmatch(path.name) or not _valid(path):
            continue
        records.append({"filename": path.name, "size": path.stat().st_size, "sha256": _sha256(path)})
    return records


def _sync_manifest(path: Path, records: list[dict[str, object]]) -> None:
    records.sort(key=lambda item: str(item["filename"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": 1, "files": records}, indent=2) + "\n")


def _configure_lfs(destination: Path, records: list[dict[str, object]]) -> None:
    if not any(int(item["size"]) > LIMIT for item in records):
        return
    git = get_tool("git")
    if not git:
        print("git is required to configure Git LFS", file=sys.stderr)
        return
    subprocess.run([git, "lfs", "install"], check=False)
    subprocess.run([git, "lfs", "track", "apex/vndk/*.apex"], check=False)


def _download(url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    aria2c = get_tool("aria2c")
    if aria2c:
        result = subprocess.run(
            [aria2c, "-x", "16", "-s", "16", "--continue=true", "-d", str(destination.parent), "-o", destination.name, url],
            check=False,
        )
        if result.returncode == 0 and destination.is_file():
            return
    curl = get_tool("curl")
    if not curl:
        raise RuntimeError("curl is required to download a public GSI asset")
    result = subprocess.run([curl, "-L", "--fail", "--retry", "2", "-C", "-", "-o", str(destination), url], check=False)
    if result.returncode or not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"could not download {url}")


def _is_sparse(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(4) == b"\x3a\xff\x26\xed"


def _is_ext4(path: Path) -> bool:
    with path.open("rb") as stream:
        stream.seek(0x438)
        return stream.read(2) == b"\x53\xef"


def _dump_apex_from_ext4(image: Path, version: int, destination: Path) -> Path | None:
    debugfs = get_tool("debugfs")
    if not debugfs:
        return None
    name = f"com.android.vndk.v{version}.apex"
    output = destination / name
    for source in (
        f"/apex/{name}",
        f"/system/apex/{name}",
        f"/system/system/apex/{name}",
        f"/system_ext/apex/{name}",
        f"/system/system_ext/apex/{name}",
    ):
        result = subprocess.run(
            [debugfs, "-R", f"dump {source} {output}", str(image)],
            capture_output=True,
            check=False,
        )
        if result.returncode == 0 and output.is_file() and output.stat().st_size:
            return output
        output.unlink(missing_ok=True)
    return None


def _extract_image(image: Path, destination: Path, scratch: Path) -> Path:
    if _is_sparse(image):
        simg2img = get_tool("simg2img")
        if not simg2img:
            raise RuntimeError("simg2img is required for a sparse GSI image")
        raw = scratch / "system.raw.img"
        result = subprocess.run([simg2img, str(image), str(raw)], check=False)
        if result.returncode:
            raise RuntimeError("simg2img failed for the GSI image")
        image = raw
    destination.mkdir(parents=True, exist_ok=True)
    if _is_ext4(image):
        debugfs = get_tool("debugfs")
        if not debugfs:
            raise RuntimeError("debugfs is required for an ext4 GSI image")
        result = subprocess.run(
            [debugfs, "-R", f"rdump / {destination}", str(image)], capture_output=True, check=False
        )
    else:
        fsck_erofs = get_tool("fsck.erofs")
        if not fsck_erofs:
            raise RuntimeError("fsck.erofs is required for an EROFS GSI image")
        result = subprocess.run([fsck_erofs, f"--extract={destination}", str(image)], check=False)
    if result.returncode:
        raise RuntimeError(f"could not extract {image}")
    return destination


def _extract_source(source: Path, kind: str, version: int, scratch: Path) -> list[Path]:
    image = scratch / "system.img"
    if kind == "xz":
        xz = get_tool("xz")
        if not xz:
            raise RuntimeError("xz is required for the selected GSI asset")
        with image.open("wb") as output:
            result = subprocess.run([xz, "-d", "-c", str(source)], stdout=output, check=False)
        if result.returncode:
            raise RuntimeError(f"xz could not unpack {source}")
    else:
        with zipfile.ZipFile(source) as archive:
            members = [item for item in archive.namelist() if Path(item).name in {"system.img", "system.img.sparse"}]
            if not members:
                raise RuntimeError(f"no system image in {source}")
            with archive.open(members[0]) as input_stream, image.open("wb") as output:
                shutil.copyfileobj(input_stream, output, 1024 * 1024)
    direct = _dump_apex_from_ext4(image, version, scratch)
    if direct is not None:
        return [direct]
    tree = scratch / "system"
    _extract_image(image, tree, scratch)
    expected = f"com.android.vndk.v{version}.apex"
    return [path for path in tree.rglob(expected) if path.is_file()]


def _download_missing(destination: Path, versions: list[int]) -> list[int]:
    missing: list[int] = []
    for version in versions:
        target = destination / f"com.android.vndk.v{version}.apex"
        if target.is_file() and _valid(target):
            print(f"v{version}: local")
            continue
        try:
            source_info = PUBLIC_SOURCES[version]
            with tempfile.TemporaryDirectory(prefix=f"nopsgsi-vndk-v{version}-") as temporary:
                temporary_path = Path(temporary)
                archive = temporary_path / Path(source_info["url"]).name
                print(f"v{version}: downloading {source_info['url']}")
                _download(source_info["url"], archive)
                expected_hash = source_info.get("sha256")
                if expected_hash and _sha256(archive) != expected_hash:
                    raise RuntimeError(f"source checksum mismatch for v{version}")
                if source_info["kind"] == "apex":
                    candidates = [archive]
                else:
                    candidates = _extract_source(archive, str(source_info["kind"]), version, temporary_path)
                valid = next((item for item in candidates if _valid(item)), None)
                if valid is None:
                    raise RuntimeError("no valid VNDK APEX found")
                if not target.exists() or not _valid(target):
                    shutil.copy2(valid, target)
                print(f"v{version}: {target} {target.stat().st_size} {_sha256(target)}")
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            print(f"v{version}: unavailable: {exc}", file=sys.stderr)
            missing.append(version)
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Find local VNDK APEX packages")
    parser.add_argument("--destination", default="apex/vndk")
    parser.add_argument("--manifest", default="apex/vndk/manifest.json")
    parser.add_argument("--download-missing", action="store_true")
    parser.add_argument("--versions", default="all", help="all or a comma separated list from v29 to v37")
    parser.add_argument("--configure-lfs", action="store_true")
    args = parser.parse_args(argv)
    destination = Path(args.destination).expanduser().resolve()
    files = _find(_roots())
    records = _copy_unique(files, destination)
    versions = list(range(29, 38))
    if args.versions.strip().lower() != "all":
        try:
            versions = sorted({int(item.strip().lower().removeprefix("v")) for item in args.versions.split(",")})
        except ValueError as exc:
            parser.error(f"invalid VNDK versions: {args.versions}")
        if any(item not in range(29, 38) for item in versions):
            parser.error("VNDK versions must be between v29 and v37")
    missing: list[int] = []
    if args.download_missing:
        missing = _download_missing(destination, versions)
        records = _manifest_records(destination)
    _sync_manifest(Path(args.manifest).expanduser().resolve(), records)
    if args.configure_lfs:
        _configure_lfs(destination, records)
    print(f"valid APEX files: {len(records)}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
