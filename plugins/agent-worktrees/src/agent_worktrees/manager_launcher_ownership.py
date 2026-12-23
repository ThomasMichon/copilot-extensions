"""Pure full-byte recognition of published Manager launchers."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import stat
from typing import Any


_OWNED_STUBS = {
    "worktree-manager.cmd": {
        "62ae2e9623bc954609d976e16ecd32676cf50ece2d3f6f3f9f024e6d97e46620",
        "d3b51a19396ab637da6bc48ddf6f8a050d011e8de4787b85b8394c9a5b3319da",
        "e5166fbe6d9bb2ffb2e18b6adb5b9fd28b6aada9be772da784508ef789b72efd",
        "fa96da97ca82f2f3ac72fc33bed22b04467ec1eee018e289bcc70d691766d858",
        "db1f2e5c3e7df70d8eee1659fd08d465485d4ad49d0bc7fb9900ff8667dd8022",
        "84c13cdc024a25402bbe1428ff13410da1ffb9b9f9c21245846bc8b02c46e443",
        "4b75cb5b0bada24cbcf1a65ba9c6bde2ae2dfaddaf37e367c5a6e564eca42ce3",
    },
    "worktree-manager.ps1": {
        "5b62b9bb3cda33f3593d3d7b5b39767c457ed71495b27b68d2610df7f64dba8c",
        "178c23ea5f11a521702b23a6055b182b3f45323697189a46c504a9e1de19351a",
        "3ca986ce56b2a4bd8ffe1a1cd20dad83ba69c8a77eb5162f66b2cf745104eeff",
        "29c2bae43865a9307665f83fb2ed3c7e24c6d661b906dc47f44950d8900febbc",
        "55d2077997a9d1528b5c1e9aba3a4eb04327366ba2460e9244254f42b42ba2db",
        "fe7809ba94fa714b866ce6f6e33d136b4b3e877db909778c41181cdd4ad0b030",
        "56e68cfacd94738a19081a5ca0e843524c7be939aa28bedc77a8e79efbf527ae",
        "aa592e68512b709c894e02be04710cacf91cd90942e40af0cfd74e031981fd71",
    },
    "worktree-manager": {
        "0d441295c7d436c25c3aaabe1ff47faaf15af161839787716b99d915fc635727",
        "6fcbee70bde487cf763063d6a2533721b4a10cabe6a19fe2a2c82108057d0ecc",
        "1d378d9461dcb0c892d1b64f443c8a38dee4ff666ca484db62697bb3424b2c65",
        "37836dbddadb559b209ec2ab08ba0f9fd062503f6794441c17c2cb9f44390ca2",
        "c23fd51c53fd009783ff161163a76f7fef4674e3822278a7ff228529e508d5b2",
        "da4d602f53b5c55c242e567c037d0a1e47cf8b7cc6bc34483234242008f5657d",
    },
}
_OWNED_APPLICATION_RENDERERS = frozenset({
    "1255fbcf99f35a95313e3508e5c6089ee1ea2da15b02bfe242edd76008894ea4",
    "11b843f66e768c0676cdef78bcb80ce62450432d9368c3296b9e39b9884d2c16",
    "0d57acb0d065fe81248ebad08b2a6e1bdd34cf4e7514c72de4143cea6190eaa9",
    "0e6b5af44b2fde1b3c1528d385430a878a33901abd3297a044863b5e04066079",
})


def owns_launcher(name: str, body: bytes | None) -> bool:
    if body is None:
        return False
    tag = rb"rem manager-installation: [0-9a-f]{64}\r\n" if name.endswith(".cmd") else (
        rb"# manager-installation: [0-9a-f]{64}\n"
    )
    stock = re.sub(rb"(?<=\n)" + tag + rb"\Z", b"", body)
    return hashlib.sha256(stock).hexdigest() in _OWNED_STUBS.get(name, ())


def _rendered_launcher(name: str, root: Path, renderer: bytes) -> bytes | None:
    code: dict[str, Any] = {"__name__": "_manager_application_launcher_renderer"}
    exec(compile(renderer, "<verified Manager launcher renderer>", "exec"), code)
    expected: str | None = code["global_binstubs"](
        "worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root,
    ).get(name)
    return expected.encode("utf-8") if expected is not None else None


def _trusted_application_renderer() -> Path:
    return (
        Path(__file__).resolve().parent / "_runtime_assets" / "scripts" / "project-manager-release"
        / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    )


def owns_current_application_launcher(name: str, body: bytes, root: Path) -> bool:
    try:
        renderer = _trusted_application_renderer().read_bytes()
    except FileNotFoundError:
        return False
    return body == _rendered_launcher(name, root, renderer)


def owns_historical_application_launcher(name: str, body: bytes, root: Path, renderer: bytes) -> bool:
    # Match the standalone bootstrap's frozen compatibility set without importing a slot.
    return (
        hashlib.sha256(renderer).hexdigest() in _OWNED_APPLICATION_RENDERERS
        and body == _rendered_launcher(name, root, renderer)
    )


def _owned_file_bytes(path: Path) -> bytes | None:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or path.resolve() != path.absolute()
        ):
            return None
        with path.open("rb") as stream:
            body = stream.read((128 << 10) + 1)
        return body if len(body) <= 128 << 10 else None
    except (OSError, ValueError, RuntimeError):
        return None


def require_application_binstub(stub: Path, roots: tuple[Path, ...]) -> None:
    body = _owned_file_bytes(stub)
    if body is not None:
        for root in dict.fromkeys(roots):
            if owns_current_application_launcher(stub.name, body, root):
                return
            marker = _owned_file_bytes(root / "current-version")
            if marker is None:
                continue
            selection = marker.decode("utf-8").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", selection) or selection.endswith("."):
                continue
            renderer = _owned_file_bytes(root / "versions" / selection / "runtime_application_binstubs.py")
            if renderer is not None and owns_historical_application_launcher(stub.name, body, root, renderer):
                return
    raise ValueError("Manager application binstub does not match the selected installation")
