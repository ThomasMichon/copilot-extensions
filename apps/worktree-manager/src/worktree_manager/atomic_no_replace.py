"""Publish an already staged entry without replacing an incumbent."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from pathlib import Path
from typing import Any


def move_no_replace(source: Path, destination: Path) -> None:
    if os.name == "nt":
        os.rename(source, destination)
        return
    library = ctypes.CDLL(None, use_errno=True)
    paths = (os.fsencode(source), os.fsencode(destination))
    move: Any
    arguments: tuple[Any, ...]
    try:
        if sys.platform == "darwin":
            move = library.renamex_np
            move.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            arguments = (*paths, 0x4)  # RENAME_EXCL
        elif sys.platform.startswith("linux"):
            move = library.renameat2
            move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            arguments = (-100, paths[0], -100, paths[1], 0x1)  # RENAME_NOREPLACE
        else:
            raise AttributeError
    except AttributeError:
        raise OSError(errno.ENOTSUP, "Exclusive file publication is unavailable", str(destination)) from None
    move.restype = ctypes.c_int
    if move(*arguments) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))
