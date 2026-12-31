"""Filesystem checks shared by album moves and artist folder renames."""

from __future__ import annotations

import ctypes
import os
import stat
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class Unavailable(ValueError):
    """The proposed folder change cannot safely go ahead."""


_SYMBOL, _FLAGS = {
    "darwin": ("renameatx_np", 0x4),  # RENAME_EXCL
    "linux": ("renameat2", 1),  # RENAME_NOREPLACE
}.get(sys.platform, ("", 0))
_RENAME = getattr(ctypes.CDLL(None, use_errno=True), _SYMBOL, None) if _SYMBOL else None


def identity(info: os.stat_result) -> str:
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise Unavailable("The folder can’t be identified safely.")
    return f"{info.st_dev}:{info.st_ino}"


def name_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


@contextmanager
def directory(root: Path, path: Path) -> Iterator[int]:
    """Pin the real parent. Neither a stored path nor a replaced directory
    may redirect a rename through a link or outside the library."""
    if path.anchor or ".." in path.parts:
        raise Unavailable("The folder is outside the library.")
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(root, flags)
    try:
        for part in path.parts:
            child = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def supported() -> bool:
    return _RENAME is not None


def rename(src: int, name: str, dst: int, target: str) -> None:
    """Plain POSIX rename can silently replace an empty destination."""
    assert _RENAME is not None  # checked before either kind of move is offered
    if _RENAME(src, os.fsencode(name), dst, os.fsencode(target), _FLAGS) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)
