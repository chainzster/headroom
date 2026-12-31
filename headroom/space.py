"""Hardlink-aware folder totals for the storage breakdown.

Each inode is counted once. Library folders are measured before downloads,
so a file hardlinked from downloads into the library counts as library space.
"""

from __future__ import annotations

import os
import stat
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

Inode = Tuple[int, int]


def folder_bytes(path: str, seen: Optional[Set[Inode]] = None) -> int:
    """Return unique regular-file bytes under path, skipping seen inodes."""
    if seen is None:
        seen = set()
    if not path or not os.path.isdir(path):
        return 0
    try:
        root_dev = os.lstat(path).st_dev
    except OSError:
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        keep_dirs = []
        for name in dirnames:
            child = os.path.join(dirpath, name)
            try:
                cinfo = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISLNK(cinfo.st_mode) or cinfo.st_dev != root_dev:
                continue
            keep_dirs.append(name)
        dirnames[:] = keep_dirs
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                info = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                continue
            seen.add(key)
            total += _size(info)
    return total


def measure_categories(groups: Sequence[Tuple[str, Sequence[str]]]) -> Dict[str, int]:
    """Measure named folder groups in order, counting each inode once."""
    seen: Set[Inode] = set()
    out = {}
    for name, roots in groups:
        total = 0
        for root in roots:
            total += folder_bytes(root, seen)
        out[name] = total
    return out


def inode_map(roots: Iterable[str]) -> Dict[Inode, int]:
    """Map each unique inode under roots to its byte size."""
    found: Dict[Inode, int] = {}
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            root_dev = os.lstat(root).st_dev
        except OSError:
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            keep_dirs = []
            for name in dirnames:
                child = os.path.join(dirpath, name)
                try:
                    cinfo = os.lstat(child)
                except OSError:
                    continue
                if stat.S_ISLNK(cinfo.st_mode) or cinfo.st_dev != root_dev:
                    continue
                keep_dirs.append(name)
            dirnames[:] = keep_dirs
            for name in filenames:
                full = os.path.join(dirpath, name)
                try:
                    info = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                key = (info.st_dev, info.st_ino)
                if key not in found:
                    found[key] = _size(info)
    return found


def paths_under(paths: Iterable[str], roots: Sequence[str]) -> bool:
    targets = [p for p in paths]
    if not targets:
        return False
    bases = []
    for root in roots or ():
        if not root:
            continue
        base = os.path.realpath(root)
        prefix = base if base == os.sep else base + os.sep
        bases.append((base, prefix))
    if not bases:
        return False
    for path in targets:
        if not path:
            return False
        real = os.path.realpath(path)
        if not any(real == base or real.startswith(prefix) for base, prefix in bases):
            return False
    return True


def _size(info: os.stat_result) -> int:
    blocks = getattr(info, "st_blocks", 0) or 0
    if blocks:
        return int(blocks) * 512
    return int(info.st_size or 0)


def download_roots(scan_path: str = "") -> List[str]:
    roots = []
    for candidate in (
        os.path.join(scan_path, "downloads") if scan_path else "",
        os.path.expanduser("~/downloads"),
        os.path.expanduser("~/Downloads"),
    ):
        if candidate and os.path.isdir(candidate) and candidate not in roots:
            roots.append(candidate)
    return roots
