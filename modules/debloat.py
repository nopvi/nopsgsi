"""Remove selected OEM packages while keeping boot files protected."""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


class DebloatError(RuntimeError):
    pass


@dataclass
class DebloatResult:
    root: Path
    mode: str
    removed: list[Path] = field(default_factory=list)
    skipped_protected: list[Path] = field(default_factory=list)


def _load_json(path: Path, fallback):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return fallback


def _relative(path: Path, root: Path) -> str:
    return "/" + path.relative_to(root).as_posix().lstrip("/")


def _protected(path: Path, root: Path, protected: list[str]) -> bool:
    value = _relative(path, root)
    for pattern in protected:
        pattern = "/" + pattern.strip("/")
        if fnmatch.fnmatch(value, pattern) or value.startswith(pattern.rstrip("/") + "/"):
            return True
        if pattern.startswith(value.rstrip("/") + "/"):
            return True
    return False


def _matches(path: Path, root: Path, patterns: list[str]) -> bool:
    value = _relative(path, root)
    return any(fnmatch.fnmatch(value, "/" + pattern.strip("/")) for pattern in patterns)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def debloat_tree(
    root: str | os.PathLike[str],
    mode: str = "none",
    whitelist_path: str | os.PathLike[str] | None = None,
    blacklist_path: str | os.PathLike[str] | None = None,
) -> DebloatResult:
    system_root = Path(root).expanduser().resolve()
    if not system_root.is_dir():
        raise DebloatError(f"system directory does not exist: {system_root}")
    mode = mode.lower()
    if mode not in {"none", "light", "aggressive"}:
        raise DebloatError(f"invalid debloat mode: {mode}")
    result = DebloatResult(system_root, mode)
    if mode == "none":
        return result
    project_root = Path(__file__).resolve().parents[1]
    whitelist_file = Path(whitelist_path) if whitelist_path else project_root / "configs" / "whitelist.json"
    blacklist_file = Path(blacklist_path) if blacklist_path else project_root / "configs" / "blacklist.json"
    whitelist_data = _load_json(whitelist_file, {})
    blacklist_data = _load_json(blacklist_file, {})
    protected = list(whitelist_data.get("protected_paths", [])) + list(whitelist_data.get("protected_prefixes", []))
    patterns = list(blacklist_data.get(mode, []))
    candidates = sorted(system_root.rglob("*"), key=lambda item: len(item.parts), reverse=True)
    handled: set[Path] = set()
    for path in candidates:
        if path in handled or not _matches(path, system_root, patterns):
            continue
        if _protected(path, system_root, protected):
            result.skipped_protected.append(path)
            continue
        if any(parent in handled for parent in path.parents):
            continue
        _remove(path)
        handled.add(path)
        result.removed.append(path)
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Debloat an extracted system tree")
    parser.add_argument("root")
    parser.add_argument("--debloat", choices=("none", "light", "aggressive"), default="none")
    parser.add_argument("--whitelist")
    parser.add_argument("--blacklist")
    args = parser.parse_args(argv)
    try:
        result = debloat_tree(args.root, args.debloat, args.whitelist, args.blacklist)
    except DebloatError as exc:
        parser.error(str(exc))
    print(f"removed: {len(result.removed)}")
    print(f"protected: {len(result.skipped_protected)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
