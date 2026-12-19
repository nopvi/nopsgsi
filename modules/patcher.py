from __future__ import annotations

import json
import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from .common import NopsgsiError

LOG = logging.getLogger("nopsgsi.patcher")
APEX_DIR = Path(__file__).resolve().parents[1] / "apex" / "vndk"
OEM_POLICY = re.compile(
    r"(?:qti|qualcomm|qcril|mtk|mediatek|sprd|unisoc|exynos|oppo|oneplus|realme|"
    r"motorola|lenovo|xiaomi|miui|huawei|samsung|vivo|transsion|tecno|infinix)",
    re.IGNORECASE,
)
KEEP_INIT = re.compile(r"^init(?:\.rc|\.usb[^/]*\.rc|\.zygote[^/]*\.rc|\.environ\.rc)$")
BOOT_DEFAULTS = {
    "ro.surface_flinger.force_hwc_copy_for_virtual_displays": "true",
    "debug.sf.latch_unsignaled": "1",
    "debug.sf.disable_backpressure": "1",
    "debug.hwui.renderer": "skiagl",
    "ro.hardware.egl": "default",
    "ro.hardware.gralloc": "default",
    "ro.hardware.vulkan": "default",
    "ro.opengles.version": "196610",
    "ro.zygote.disable_gl_preload": "true",
    "debug.renderengine.backend": "skiagl",
    "audio.offload.disable": "1",
    "audio.deep_buffer.media": "true",
    "persist.audio.fluence.voicecall": "false",
    "persist.audio.fluence.speaker": "false",
    "ro.control_privapp_permissions": "log",
    "ro.adb.secure": "0",
    "ro.debuggable": "1",
    "persist.sys.usb.config": "adb",
    "ro.setupwizard.mode": "OPTIONAL",
    "ro.boot.verifiedbootstate": "green",
    "ro.boot.flash.locked": "1",
    "ro.build.display.id": "NOPSGSI-AB",
    "ro.vndk.apex.compatible": "true",
}


def parse_vndk_versions(value: str) -> list[int] | None:
    if value.strip().lower() == "all":
        return None
    versions = []
    for token in value.split(","):
        token = token.strip().lower().removeprefix("v")
        if not token.isdigit() or not 29 <= int(token) <= 37:
            raise NopsgsiError(f"Invalid VNDK version {token!r}; expected 29 through 37")
        versions.append(int(token))
    return sorted(set(versions))


def _valid_apex(path: Path) -> bool:
    try:
        import zipfile
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            return "apex_manifest.pb" in names and "apex_payload.img" in names
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def inject_vndk(root: Path, target: str = "all", apex_dir: Path = APEX_DIR) -> list[int]:
    requested = parse_vndk_versions(target)
    manifest_path = apex_dir / "manifest.json"
    if not manifest_path.exists():
        if requested is None:
            LOG.warning("No VNDK manifest found at %s", manifest_path)
            return []
        raise NopsgsiError(f"No VNDK manifest found at {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    entries = {int(item["version"]): item for item in manifest.get("apexes", [])}
    versions = requested if requested is not None else sorted(entries)
    destination = root / "system" / "apex"
    destination.mkdir(parents=True, exist_ok=True)
    injected = []
    missing = []
    for version in versions:
        entry = entries.get(version)
        filename = f"com.android.vndk.v{version}.apex"
        source = apex_dir / filename
        if not source.is_file() or not _valid_apex(source):
            missing.append(version)
            continue
        target_path = destination / filename
        if target_path.exists() and _valid_apex(target_path):
            LOG.info("Keeping valid source APEX %s", target_path)
        else:
            shutil.copy2(source, target_path)
        os.chmod(target_path, 0o644)
        try:
            os.chown(target_path, 0, 0)
        except PermissionError:
            pass
        injected.append(version)
        if entry is not None:
            entry["filename"] = filename
    if requested is not None and missing:
        raise NopsgsiError("Requested VNDK APEX files are missing or invalid: " +
                           ", ".join(f"v{version}" for version in missing))
    if missing:
        LOG.warning("Local VNDK APEX files are unavailable: %s",
                    ", ".join(f"v{version}" for version in missing))
    if injected:
        labels = root / "system" / "etc" / "selinux" / "plat_file_contexts"
        labels.parent.mkdir(parents=True, exist_ok=True)
        existing = labels.read_text(errors="replace") if labels.exists() else ""
        lines = existing.rstrip().splitlines()
        for version in injected:
            line = (rf"/system/apex/com\.android\.vndk\.v{version}\.apex "
                    r"u:object_r:system_file:s0")
            if line not in lines:
                lines.append(line)
        labels.write_text("\n".join(lines) + "\n")
        _write_vndk_compat(root, injected)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return injected


def _write_vndk_compat(root: Path, versions: list[int]) -> None:
    props = root / "system" / "build.prop"
    if not props.exists():
        props = root / "build.prop"
    if props.exists():
        values = [line for line in props.read_text(errors="replace").splitlines()
                  if not line.startswith(("ro.vndk.apex.versions=", "ro.vndk.apex.compatible="))]
        values.extend(("ro.vndk.apex.compatible=true",
                       "ro.vndk.apex.versions=" + ",".join(map(str, versions)),
                       "ro.vndk.lite=true"))
        props.write_text("\n".join(values) + "\n")
    mapping = root / "system" / "etc" / "selinux" / "mapping"
    for version in versions:
        mapping_file = mapping / f"{version}.0.cil"
        if not mapping_file.exists():
            LOG.warning("Platform SELinux mapping is absent: %s", mapping_file)
    metadata = root / "etc" / "nopsgsi" / "vndk-compat.json"
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({"versions": versions, "legacy_vendor_compat": True}, indent=2) + "\n")


def _remove_oem_policy_forms(path: Path) -> int:
    text = path.read_text(errors="replace")
    forms = []
    start = None
    depth = 0
    in_string = False
    escaped = False
    comment = False
    for index, char in enumerate(text):
        if comment:
            if char == "\n":
                comment = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == ";":
            comment = True
            continue
        if char == '"':
            in_string = True
            continue
        if char == "(":
            if depth == 0:
                start = index
            depth += 1
        elif char == ")" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                forms.append((start, index + 1, text[start:index + 1]))
                start = None
    if depth or in_string:
        LOG.warning("CIL has unbalanced syntax; leaving %s unchanged", path)
        return 0
    removals = [(a, b) for a, b, form in forms
                if OEM_POLICY.search(form) and re.match(r"\(\s*(?:type|typeattribute|typeattributeset|allow|neverallow|genfscon|typetransition|type_transition)\b", form)]
    if not removals:
        return 0
    pieces = []
    cursor = 0
    for a, b in removals:
        pieces.append(text[cursor:a])
        cursor = b
    pieces.append(text[cursor:])
    path.write_text("".join(pieces))
    return len(removals)


def _sanitize_selinux(root: Path) -> None:
    total = 0
    for name in ("plat_sepolicy.cil", "system_ext_sepolicy.cil"):
        for path in root.rglob(name):
            removed = _remove_oem_policy_forms(path)
            total += removed
            if removed:
                LOG.info("Removed %d OEM-specific CIL forms from %s", removed, path)
    if total:
        LOG.info("Removed %d OEM-specific SELinux policy forms", total)


def _relax_vintf(path: Path) -> None:
    text = path.read_text(errors="replace")
    text = re.sub(r'(<(?:hal|sepolicy|kernel|xmlfile|avb)\b[^>]*\boptional\s*=\s*["\'])false(["\'])',
                  r"\1true\2", text, flags=re.IGNORECASE)
    path.write_text(text)


def _strip_fstab_flags(path: Path) -> None:
    strict = re.compile(r"^(?:avb(?:=.*)?|avb_keys(?:=.*)?|verify(?:=.*)?|forceencrypt(?:=.*)?|fileencryption(?:=.*)?|metadata_encryption(?:=.*)?)$")
    lines = []
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            lines.append(line)
            continue
        parts = line.split()
        if len(parts) < 4:
            lines.append(line)
            continue
        def clean(options: str) -> str:
            return ",".join(token for token in options.split(",") if not strict.match(token))
        parts[3] = clean(parts[3])
        if len(parts) > 4:
            parts[4] = clean(parts[4])
        lines.append("\t".join(parts))
    path.write_text("\n".join(lines) + "\n")


def _clean_init(root: Path) -> None:
    init_roots = [root / "etc" / "init", *root.rglob("etc/init")]
    for init_root in dict.fromkeys(init_roots):
        if not init_root.exists():
            continue
        hw_init = init_root / "hw"
        for path in list(hw_init.glob("init.*.rc")) if hw_init.exists() else []:
            if KEEP_INIT.match(path.name):
                continue
            path.unlink(missing_ok=True)
        for path in list(init_root.rglob("*.rc")):
            if OEM_POLICY.search(path.name):
                path.unlink(missing_ok=True)
    for path in list(root.rglob("fstab.*")):
        if path.is_file():
            _strip_fstab_flags(path)
    overlay_roots = [root / "overlay", *root.rglob("overlay")]
    for overlay_root in overlay_roots:
        if not overlay_root.exists():
            continue
        for path in list(overlay_root.iterdir()):
            if re.search(r"display|notch|finger|fp|cutout", path.name, re.IGNORECASE):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
    daemon_patterns = re.compile(r"(?:^|/)(?:qti[^/]*|qmuxd|mtk[^/]*|unisoc[^/]*|sprd[^/]*|exynos[^/]*)(?:$|\.)", re.I)
    for path in list(root.rglob("*")):
        if path.is_file() and daemon_patterns.search(path.relative_to(root).as_posix()):
            path.unlink(missing_ok=True)
    duplicate_rild = re.compile(r"^rild(?:[_-](?:oem|vendor|[0-9]+)|[0-9]+)$", re.I)
    for path in list(root.rglob("*")):
        if path.is_file() and (duplicate_rild.match(path.name) or
                               re.match(r"^init\.rild(?:[_-](?:oem|vendor|[0-9]+)|[0-9]+)\.rc$", path.name, re.I)):
            path.unlink(missing_ok=True)


def _patch_build_props(root: Path) -> None:
    properties = list(root.glob("build.prop"))
    properties.extend(root.glob("**/build.prop"))
    for path in dict.fromkeys(properties):
        if not path.is_file():
            continue
        lines = []
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith("ro.product.system.") or line.startswith("ro.board.platform="):
                continue
            if any(line.startswith(key + "=") for key in BOOT_DEFAULTS):
                continue
            lines.append(line)
        lines.extend(f"{key}={value}" for key, value in BOOT_DEFAULTS.items())
        path.write_text("\n".join(lines) + "\n")


def _patch_vintf(root: Path) -> None:
    vintf_roots = [root / "etc" / "vintf", *root.rglob("etc/vintf")]
    for vintf in dict.fromkeys(vintf_roots):
        if not vintf.exists():
            continue
        for path in vintf.rglob("*.xml"):
            if path.name == "manifest.xml" or "compatibility_matrix" in path.name:
                _relax_vintf(path)


def _install_boot_hook(root: Path) -> None:
    init = root / "system" / "etc" / "init"
    init.mkdir(parents=True, exist_ok=True)
    hook = init / "nopsgsi_boot.rc"
    hook.write_text(
        "on early-init\n"
        "    setprop ro.setupwizard.mode OPTIONAL\n"
        "\n"
        "on boot\n"
        "    start adbd\n"
    )


def _ensure_file_contexts(root: Path) -> None:
    context_path = root / "system" / "etc" / "selinux" / "plat_file_contexts"
    context_path.parent.mkdir(parents=True, exist_ok=True)
    existing = context_path.read_text(errors="replace") if context_path.exists() else ""
    lines = existing.rstrip().splitlines()
    for path in ("system", "product", "system_ext", "mi_ext", "my_product",
                 "my_region", "tr_product", "tr_mi", "tr_region"):
        line = rf"/{path}(/.*)? u:object_r:system_file:s0"
        if line not in lines:
            lines.append(line)
    context_path.write_text("\n".join(lines) + "\n")


def patch_system(root: Path, target_vndk: str = "all", apex_dir: Path = APEX_DIR) -> list[int]:
    if not root.is_dir():
        raise NopsgsiError(f"Merged system tree not found: {root}")
    versions = inject_vndk(root, target_vndk, apex_dir)
    _sanitize_selinux(root)
    _patch_vintf(root)
    _clean_init(root)
    _patch_build_props(root)
    _install_boot_hook(root)
    _ensure_file_contexts(root)
    return versions
