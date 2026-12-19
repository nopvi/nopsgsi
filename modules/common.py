from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable

LOG = logging.getLogger("nopsgsi")


class NopsgsiError(RuntimeError):
    pass


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise NopsgsiError(f"Required system tool not found: {name}")
    return path


def run(command: Iterable[str | os.PathLike[str]], *, check: bool = True,
        capture: bool = False, cwd: Path | None = None) -> subprocess.CompletedProcess:
    args = [os.fspath(arg) for arg in command]
    LOG.debug("$ %s", " ".join(args))
    result = subprocess.run(args, cwd=cwd, text=True,
                           stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE if capture else None,
                           check=False)
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip() if capture else ""
        raise NopsgsiError(f"Command failed ({result.returncode}): {args[0]} {detail}")
    return result


def copy_tree(source: Path, destination: Path) -> None:
    """Overlay a tree while retaining host-visible modes, links and xattrs."""
    source = source.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(source, followlinks=False):
        rel = Path(root).relative_to(source)
        target_root = destination / rel
        target_root.mkdir(parents=True, exist_ok=True)
        _copy_metadata(Path(root), target_root)
        for name in list(dirs) + files:
            src = Path(root) / name
            rel_item = src.relative_to(source)
            dst = destination / rel_item
            if src.is_symlink():
                if dst.exists() or dst.is_symlink():
                    if dst.is_dir() and not dst.is_symlink():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(src), dst)
                try:
                    info = src.lstat()
                    os.chown(dst, info.st_uid, info.st_gid, follow_symlinks=False)
                except (PermissionError, OSError):
                    pass
                _copy_xattrs(src, dst)
                continue
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
                _copy_metadata(src, dst)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst, follow_symlinks=False)
            _copy_metadata(src, dst)
            _copy_xattrs(src, dst)


def _copy_metadata(source: Path, destination: Path) -> None:
    try:
        info = source.stat(follow_symlinks=False)
    except OSError:
        pass
        return
    try:
        os.chown(destination, info.st_uid, info.st_gid, follow_symlinks=False)
    except (PermissionError, OSError):
        pass
    try:
        shutil.copystat(source, destination, follow_symlinks=False)
    except OSError:
        pass


def _copy_xattrs(source: Path, destination: Path) -> None:
    if not hasattr(os, "listxattr"):
        return
    try:
        for key in os.listxattr(source, follow_symlinks=False):
            try:
                os.setxattr(destination, key,
                            os.getxattr(source, key, follow_symlinks=False),
                            follow_symlinks=False)
            except OSError:
                pass
    except OSError:
        pass


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)
