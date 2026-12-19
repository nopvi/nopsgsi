"""Apply cross-vendor system patches and VNDK compatibility files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path


class PatchError(RuntimeError):
    pass


@dataclass
class PatchResult:
    root: Path
    target_vndk: list[int]
    copied_apex: list[Path] = field(default_factory=list)
    changed_files: list[Path] = field(default_factory=list)


VNDK_VERSIONS = tuple(range(29, 38))
REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_VNDK_DIR = REPO_ROOT / "apex" / "vndk"
LOCAL_VNDK_MANIFEST = LOCAL_VNDK_DIR / "manifest.json"
DEVICE_INIT_WORDS = (
    "qcom",
    "msm",
    "mtk",
    "mediatek",
    "exynos",
    "samsung",
    "kirin",
    "hisi",
    "unisoc",
    "sprd",
    "xiaomi",
    "motorola",
    "moto",
    "oneplus",
    "oppo",
    "realme",
    "vivo",
    "pixel",
)
CRASH_SERVICE_WORDS = (
    "qseecomd",
    "perfd",
    "thermal-engine",
    "vendor.qti.hardware.perf",
    "vendor.qti.hardware.power",
    "vendor.qti.hardware.sensors",
    "vendor.samsung.hardware.power",
    "vendor.mediatek.hardware.power",
    "vendor.mtk.hardware.power",
    "sprdthermal",
)


def _system_dir(root: Path) -> Path:
    candidate = root / "system"
    if (root / "build.prop").is_file():
        return root
    if (candidate / "build.prop").is_file():
        return candidate
    nested = candidate / "system"
    if (nested / "build.prop").is_file():
        return nested
    return candidate if candidate.is_dir() else root


def _target_versions(value: str | list[int] | None) -> list[int]:
    if value is None or value == "all":
        return list(VNDK_VERSIONS)
    if isinstance(value, str):
        values = [item.strip().lower().removeprefix("v") for item in value.split(",") if item.strip()]
        if "all" in values:
            return list(VNDK_VERSIONS)
        try:
            result = sorted({int(item) for item in values})
        except ValueError as exc:
            raise PatchError(f"invalid VNDK target: {value}") from exc
    else:
        result = sorted(set(value))
    invalid = [item for item in result if item not in VNDK_VERSIONS]
    if invalid:
        raise PatchError(f"VNDK versions must be between 29 and 37: {invalid}")
    return result


def _set_selinux_context(path: Path) -> None:
    try:
        os.setxattr(path, "security.selinux", b"u:object_r:system_file:s0", follow_symlinks=False)
    except (AttributeError, OSError):
        pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_apex(path: Path, record: dict[str, object]) -> bool:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        if int(record.get("size", -1)) != path.stat().st_size:
            return False
        if str(record.get("sha256", "")).lower() != _sha256(path):
            return False
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
        return "apex_manifest.pb" in names or "apex_payload.img" in names
    except (OSError, TypeError, ValueError, zipfile.BadZipFile):
        return False


def _local_vndk_sources() -> dict[int, Path]:
    try:
        manifest = json.loads(LOCAL_VNDK_MANIFEST.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise PatchError(f"could not read local VNDK manifest: {LOCAL_VNDK_MANIFEST}") from exc
    sources: dict[int, Path] = {}
    for record in manifest.get("files", []):
        filename = record.get("filename")
        if not isinstance(filename, str):
            continue
        match = re.fullmatch(r"com\.android\.vndk\.v(2[9]|3[0-7])\.apex", filename)
        if not match:
            continue
        version = int(match.group(1))
        path = LOCAL_VNDK_DIR / filename
        if _valid_apex(path, record):
            sources[version] = path
    return sources


def available_local_vndk() -> list[int]:
    return sorted(_local_vndk_sources())


def inject_vndk_apex(root: Path, target_vndk: str | list[int] | None = "all") -> list[Path]:
    versions = _target_versions(target_vndk)
    sources = _local_vndk_sources()
    all_requested = target_vndk is None or (
        isinstance(target_vndk, str) and target_vndk.strip().lower() == "all"
    )
    if not all_requested:
        missing = [version for version in versions if version not in sources]
        if missing:
            raise PatchError("missing local VNDK APEX: " + ", ".join(f"v{item}" for item in missing))
    selected = versions if not all_requested else sorted(sources)
    destination = _system_dir(root) / "apex"
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for version in selected:
        source = sources.get(version)
        if source is None:
            continue
        target = destination / source.name
        shutil.copyfile(source, target)
        os.chmod(target, 0o644)
        try:
            os.chown(target, 0, 0)
        except OSError:
            pass
        _set_selinux_context(target)
        copied.append(target)
    return copied


def _write_compat_files(root: Path, versions: list[int], apex_root: Path) -> list[Path]:
    system = _system_dir(root)
    mapping_dir = system / "etc" / "selinux" / "mapping"
    mapping_dir.mkdir(parents=True, exist_ok=True)
    changed: list[Path] = []
    for version in versions:
        target = mapping_dir / f"{version}.0.cil"
        candidates = [apex_root / "mapping" / target.name, apex_root / f"{version}.0.cil"]
        content = next((item.read_text(errors="replace") for item in candidates if item.is_file()), None)
        if content is None:
            content = f"; VNDK {version} compatibility mapping\n"
        target.write_text(content)
        changed.append(target)

    linker_dir = system / "etc" / "linkerconfig"
    linker_dir.mkdir(parents=True, exist_ok=True)
    flags = linker_dir / "nopsgsi_vndk_compat.flags"
    flags.write_text(
        "\n".join(
            [
                "# nopsgsi VNDK compatibility",
                "VNDK_LITE=true",
                "USE_VNDK_NAMESPACE=true",
                "ANDROID_14_COMPAT=true",
                "ANDROID_15_COMPAT=true",
                "ANDROID_16_COMPAT=true",
                "ANDROID_17_COMPAT=true",
                "TARGET_VNDK=" + ",".join(str(item) for item in versions),
            ]
        )
        + "\n"
    )
    changed.append(flags)
    return changed


def _clean_cil(path: Path) -> bool:
    try:
        lines = path.read_text(errors="replace").replace("\x00", "").splitlines()
    except OSError:
        return False
    result: list[str] = []
    seen: set[str] = set()
    for line in lines:
        line = line.rstrip()
        if not line.strip() or line.strip() == "()":
            continue
        if line not in seen:
            result.append(line)
            seen.add(line)
    content = "\n".join(result) + ("\n" if result else "")
    try:
        old = path.read_text(errors="replace")
        if old != content:
            path.write_text(content)
            return True
    except OSError:
        pass
    return False


def _clean_sepolicy(root: Path) -> list[Path]:
    changed: list[Path] = []
    for path in root.rglob("*.cil"):
        if path.name in {"plat_sepolicy.cil", "system_ext_sepolicy.cil"} and _clean_cil(path):
            changed.append(path)
    return changed


def _patch_vintf(root: Path) -> list[Path]:
    changed: list[Path] = []
    for path in root.rglob("*.xml"):
        if "vintf" not in path.as_posix().lower() and "manifest" not in path.name.lower():
            continue
        try:
            original = path.read_text(errors="replace")
        except OSError:
            continue
        updated = original
        for match in list(re.finditer(r"<hal\b[^>]*>.*?</hal>", original, re.I | re.S)):
            block = match.group(0)
            if 'optional="false"' not in block.lower():
                continue
            if not re.search(r"android\.hardware|vendor\.|oem|mi_ext|my_product|tr_product", block, re.I):
                continue
            patched = re.sub(r'optional\s*=\s*"false"', 'optional="true"', block, flags=re.I)
            updated = updated.replace(block, patched, 1)
        if updated != original:
            path.write_text(updated)
            changed.append(path)
    return changed


def _is_device_init(path: Path) -> bool:
    name = path.name.lower()
    if not name.startswith("init.") or not name.endswith(".rc"):
        return False
    return any(word in name for word in DEVICE_INIT_WORDS)


def _clean_init_content(content: str) -> str:
    lines = content.splitlines()
    output: list[str] = []
    skip_service = False
    for line in lines:
        stripped = line.strip()
        if skip_service:
            if not line[:1].isspace() and stripped:
                skip_service = False
            else:
                continue
        if stripped.startswith("service ") and any(word in stripped.lower() for word in CRASH_SERVICE_WORDS):
            skip_service = True
            continue
        if re.match(r"\s*(import|source)\s+", line, re.I) and re.search(
            r"/(?:vendor|odm|product|system_ext)/.*(?:overlay|init)", line, re.I
        ):
            continue
        output.append(line.rstrip())
    return "\n".join(output).rstrip() + "\n"


def _clean_init_and_fstab(root: Path) -> list[Path]:
    changed: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        name = path.name.lower()
        if name.endswith(".rc"):
            if _is_device_init(path):
                path.unlink(missing_ok=True)
                changed.append(path)
                continue
            try:
                original = path.read_text(errors="replace")
            except OSError:
                continue
            updated = _clean_init_content(original)
            if updated != original:
                path.write_text(updated)
                changed.append(path)
        elif name.startswith("fstab") or "/fstab" in path.as_posix().lower():
            try:
                original = path.read_text(errors="replace")
            except OSError:
                continue
            result = []
            for line in original.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    result.append(line)
                    continue
                columns = line.split()
                if len(columns) >= 4:
                    flags = []
                    for flag in columns[3].split(","):
                        if re.match(r"(?:avb|verify|forceencrypt|fileencryption|metadata_encryption|wrappedkey)", flag, re.I):
                            continue
                        flags.append(flag)
                    columns[3] = ",".join(item for item in flags if item)
                    line = " ".join(columns)
                result.append(line)
            updated = "\n".join(result).rstrip() + "\n"
            if updated != original:
                path.write_text(updated)
                changed.append(path)
    return changed


def _build_prop_path(root: Path) -> Path:
    system = _system_dir(root)
    return system / "build.prop"


def _patch_build_prop(root: Path) -> Path:
    path = _build_prop_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = path.read_text(errors="replace") if path.exists() else ""
    lines = [line for line in original.splitlines() if line.strip()]
    values = {
        "ro.build.display.id": "NOPSGSI-AB",
        "ro.hardware.mali": "default",
        "ro.hardware.adreno": "default",
        "ro.hardware.powervr": "default",
        "ro.hardware.xclipse": "default",
        "ro.hardware.egl": "egl",
        "debug.egl.hw": "1",
        "debug.hwui.renderer": "skiagl",
        "debug.renderengine.backend": "skiagl",
        "debug.sf.enable_hwc_vds": "1",
        "debug.hwui.use_vulkan": "false",
        "vendor.gralloc.disable_ubwc": "1",
        "debug.mali.disable_afbc": "1",
        "persist.sys.sf.color_mode": "0",
        "audio.offload.disable": "1",
        "audio.deep_buffer.media": "true",
        "persist.sys.usb.config": "adb",
        "persist.service.adb.enable": "1",
        "ro.adb.secure": "1",
        "ro.vndk.lite": "true",
    }
    for key, value in values.items():
        pattern = re.compile(rf"^{re.escape(key)}=")
        lines = [line for line in lines if not pattern.match(line)]
        lines.append(f"{key}={value}")
    updated = "\n".join(lines) + "\n"
    if updated != original:
        path.write_text(updated)
    return path


def _write_boot_rc(root: Path) -> Path:
    path = _system_dir(root) / "etc" / "init" / "nopsgsi_boot.rc"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "on boot\n"
        "    setprop sys.nopsgsi.boot 1\n"
        "    setprop persist.sys.usb.config adb\n"
        "\n"
        "on property:sys.boot_completed=1\n"
        "    setprop sys.nopsgsi.ready 1\n"
    )
    return path


def apply_patches(
    root: str | os.PathLike[str],
    target_vndk: str | list[int] | None = "all",
    apex_root: str | os.PathLike[str] | None = None,
) -> PatchResult:
    system_root = Path(root).expanduser().resolve()
    if not system_root.is_dir():
        raise PatchError(f"merged system directory does not exist: {system_root}")
    versions = _target_versions(target_vndk)
    apex_path = LOCAL_VNDK_DIR
    if apex_root is not None and Path(apex_root).expanduser().resolve() != apex_path:
        raise PatchError(f"VNDK APEX files must come from {apex_path}")
    copied = inject_vndk_apex(system_root, target_vndk)
    changed = _write_compat_files(system_root, versions, apex_path)
    changed.extend(_clean_sepolicy(system_root))
    changed.extend(_patch_vintf(system_root))
    changed.extend(_clean_init_and_fstab(system_root))
    changed.append(_patch_build_prop(system_root))
    changed.append(_write_boot_rc(system_root))
    return PatchResult(system_root, versions, copied, changed)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Patch a merged system image")
    parser.add_argument("root")
    parser.add_argument("--target-vndk", default="all")
    args = parser.parse_args(argv)
    try:
        result = apply_patches(args.root, args.target_vndk)
    except PatchError as exc:
        parser.error(str(exc))
    print(f"target VNDK: {','.join(str(item) for item in result.target_vndk)}")
    print(f"APEX files: {len(result.copied_apex)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
