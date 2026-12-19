from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path

from .common import NopsgsiError

LOG = logging.getLogger("nopsgsi.debloat")
CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"
PROTECTED = {
    "framework", "systemui", "settings", "teleservice", "telecom", "phone",
    "networkstack", "webview", "keychain", "packageinstaller",
    "permissioncontroller", "launcher", "setupwizard", "ims", "imsservice",
    "bluetooth", "bluetoothmidi", "nfc", "nfcservice", "rild", "radio",
}
PROTECTED_FRAGMENTS = (
    "systemui", "teleservice", "telecom", "networkstack", "webview", "keychain",
    "packageinstaller", "permissioncontroller", "launcher", "setupwizard", "ims",
    "ril", "bluetooth", "nfc", "framework", "settings", "phone",
)


def _protected(path: Path, root: Path, config: dict) -> bool:
    relative = path.relative_to(root).as_posix().lower()
    parts = [part.lower() for part in Path(relative).parts]
    if any(part in PROTECTED for part in parts):
        return True
    package = path.name.lower()
    if any(token in package for token in PROTECTED_FRAGMENTS):
        return True
    configured = [item.lower() for item in config.get("protected_paths", [])]
    configured.extend(item.lower() for item in config.get("whitelist", {}).get("protected_paths", []))
    if any(relative == item or relative.startswith(item.rstrip("/") + "/") for item in configured):
        return True
    configured_packages = [item.lower() for item in config.get("protected_packages", [])]
    configured_packages.extend(item.lower() for item in config.get("whitelist", {}).get("protected_packages", []))
    fragments = ["systemui", "teleservice", "telecom", "networkstack", "webview",
                 "keychain", "packageinstaller", "permissioncontroller", "launcher",
                 "setupwizard", "ims", "ril", "bluetooth", "nfc", "framework",
                 "settings", "phone"]
    fragments.extend(item.lower() for item in config.get("whitelist", {}).get("protected_fragments", []))
    if any(item in package for item in fragments):
        return True
    return any(package == item or package.startswith(item + "-") for item in configured_packages)


def _matches(path: Path, root: Path, rules: list[str]) -> bool:
    value = path.relative_to(root).as_posix().lower()
    name = path.name.lower()
    for rule in rules:
        rule = rule.lower()
        if rule.startswith("re:"):
            if re.search(rule[3:], value):
                return True
        elif value == rule or name == rule:
            return True
    return False


def debloat_system(root: Path, level: str = "light",
                   config_path: Path | None = None) -> list[str]:
    if level not in {"none", "light", "aggressive"}:
        raise NopsgsiError(f"Unknown debloat level: {level}")
    if level == "none":
        return []
    config_path = config_path or CONFIG_DIR / "blacklist.json"
    config = json.loads(config_path.read_text())
    whitelist_path = CONFIG_DIR / "whitelist.json"
    config["whitelist"] = json.loads(whitelist_path.read_text()) if whitelist_path.exists() else {}
    rules = list(config.get("light", []))
    if level == "aggressive":
        rules.extend(config.get("aggressive", []))
    removed = []
    candidates = sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True)
    for path in candidates:
        if not path.exists() and not path.is_symlink():
            continue
        if not (path.is_dir() or path.is_symlink()):
            continue
        if not _matches(path, root, rules) or _protected(path, root, config):
            continue
        # Protect parents of any protected path. Only application and known payload roots are candidates.
        relative_parts = path.relative_to(root).parts
        if len(relative_parts) < 2 or relative_parts[-2].lower() not in {
            "app", "priv-app", "overlay", "media", "etc", "framework",
        }:
            continue
        relative = path.relative_to(root).as_posix().lower()
        if relative == "framework" or relative.startswith("framework/") or \
                relative == "system/framework" or relative.startswith("system/framework/"):
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        removed.append(path.relative_to(root).as_posix())
        LOG.info("Removed %s", removed[-1])
    return removed
