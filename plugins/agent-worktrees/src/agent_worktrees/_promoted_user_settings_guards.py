"""Mirror read-lease and installed-plugin cache guards for user-global settings sync."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any

from plugin_resolve import PROMOTED_MARKETPLACE_NAME

from .promoted_footprint_ledger import PromotedFootprintOverlayError

_INTERRUPTED_PROMOTION_MARKER = ".local-promotion-in-progress.json"
_WIN_LOCK_OFFSET = 1 << 30
_MAX_IC_SCAN_BYTES = 512 * 1024
_READER_FILES = ("_installation_context_deployment.py", "installation_context.py", "installation-context.sh", "json-query.awk")


def is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400)


def require_plain_ancestors_and_leaf(path: Path, *, allow_missing: bool = False) -> None:
    if ".." in path.parts:
        raise PromotedFootprintOverlayError(f"Path must not contain parent traversal: {path}")
    for cand in reversed((path, *path.parents)):
        try:
            info = cand.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(f"Refusing linked/reparse path: {cand}")
    if not allow_missing:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise PromotedFootprintOverlayError(f"Missing path: {path}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(f"Refusing linked/reparse path: {path}")


def has_interrupted_promotion(main_market: Path) -> bool:
    """True when ``main-marketplace`` carries an interrupted promotion or raw-checkout marker."""
    return bool(
        os.path.lexists(main_market / _INTERRUPTED_PROMOTION_MARKER)
        or os.path.lexists(main_market / ".changefiles")
    )


def _shared_mirror_lock_op(fd: int, *, unlock: bool) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Ov(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE),
            ]

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        ov = _Ov(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        if unlock:
            k.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Ov)]
            k.UnlockFileEx.restype = wintypes.BOOL
            return bool(k.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(ov)))
        k.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Ov)]
        k.LockFileEx.restype = wintypes.BOOL
        if k.LockFileEx(msvcrt.get_osfhandle(fd), 0x1, 0, 1, 0, ctypes.byref(ov)):
            return True
        err = ctypes.get_last_error()
        if err in {33, 5}:
            return False
        raise ctypes.WinError(err)
    import fcntl

    if unlock:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise


@contextlib.contextmanager
def hold_main_marketplace_read_lease(main_market: Path, *, timeout: float = 5.0) -> Iterator[Path]:
    """Hold the shared reader lock on ``.<name>.rw.lock`` while validating and stamping."""
    target = Path(main_market).absolute()
    require_plain_ancestors_and_leaf(target, allow_missing=False)
    lp = target.parent / f".{target.name}.rw.lock"
    require_plain_ancestors_and_leaf(lp, allow_missing=True)
    lp.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise PromotedFootprintOverlayError(f"Failed to open mirror read lease {lp}: {exc}") from exc
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PromotedFootprintOverlayError(f"Mirror read lease is not a regular file: {lp}")
        while not _shared_mirror_lock_op(fd, unlock=False):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise PromotedFootprintOverlayError(f"Timed out waiting for mirror read lease: {lp}")
            time.sleep(min(0.02, rem))
        acquired = True
        yield target
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                _shared_mirror_lock_op(fd, unlock=True)
        os.close(fd)


def _stat_token(path: Path) -> tuple[bool, int, int, int, int]:
    try:
        st = path.lstat()
        return True, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size
    except OSError:
        return False, 0, 0, 0, 0


def installed_plugins_cache_revision(copilot_home: Path) -> tuple[tuple[bool, int, int, int, int], ...]:
    """Constant-size O(1) cache revision checked inside ``settings.json.lock``."""
    ir = copilot_home / "installed-plugins"
    return (_stat_token(copilot_home / "config.json"), _stat_token(ir), _stat_token(ir / PROMOTED_MARKETPLACE_NAME))


def installed_plugins_dir_fingerprint(copilot_home: Path) -> tuple[bool, int, int, tuple[tuple[str, int, int, int, int], ...]]:
    """Stat-only fingerprint of installed plugin dirs and reader files (outside locks only)."""
    idir = copilot_home / "installed-plugins" / PROMOTED_MARKETPLACE_NAME
    try:
        info = idir.lstat()
    except OSError:
        return False, 0, 0, ()
    out: list[tuple[str, int, int, int, int]] = []
    try:
        for pdir in sorted(idir.iterdir(), key=lambda p: p.name):
            pst = pdir.lstat()
            out.append((pdir.name, pst.st_dev, pst.st_ino, pst.st_mtime_ns, pst.st_size))
            ic = pdir / "scripts" / "installation-context"
            try:
                ist = ic.lstat()
            except OSError:
                continue
            out.append((f"{pdir.name}/ic", ist.st_dev, ist.st_ino, ist.st_mtime_ns, ist.st_size))
            for fn in _READER_FILES:
                try:
                    fst = (ic / fn).lstat()
                    out.append((f"{pdir.name}/{fn}", fst.st_dev, fst.st_ino, fst.st_mtime_ns, fst.st_size))
                except OSError:
                    pass
    except OSError:
        return True, info.st_mtime_ns, info.st_size, (("<error>", 0, 0, 0, 0),)
    return True, info.st_mtime_ns, info.st_size, tuple(out)


def _incompatible_plugins_under(plugins_root: Path, *, root_label: str) -> list[str]:
    if not os.path.lexists(plugins_root):
        return []
    bad: list[str] = []
    try:
        require_plain_ancestors_and_leaf(plugins_root, allow_missing=False)
        if not plugins_root.is_dir():
            return [root_label]
        for pdir in sorted(plugins_root.iterdir(), key=lambda p: p.name):
            if is_link_or_reparse(pdir):
                bad.append(pdir.name); continue
            if not pdir.is_dir(): continue
            ic = pdir / "scripts" / "installation-context"
            if not os.path.lexists(ic): continue
            if is_link_or_reparse(ic) or not ic.is_dir():
                bad.append(pdir.name); continue
            dep, mono, sh = ic / "_installation_context_deployment.py", ic / "installation_context.py", ic / "installation-context.sh"
            py_r = dep if os.path.lexists(dep) else (mono if os.path.lexists(mono) else None)
            checks = ([((py_r), "_logical_standing_main_source", False)] if py_r else []) + ([(sh, "resolve_standing_main_logical_source", True)] if os.path.lexists(sh) else [])
            ok = True
            for c, mk, needs_awk in checks:
                if is_link_or_reparse(c) or not c.is_file() or c.lstat().st_size > _MAX_IC_SCAN_BYTES:
                    ok = False; break
                with c.open("rb") as s:
                    if mk.encode("ascii") not in s.read(_MAX_IC_SCAN_BYTES):
                        ok = False; break
                if needs_awk:
                    awk = ic / "json-query.awk"
                    if not os.path.lexists(awk) or is_link_or_reparse(awk) or not awk.is_file() or awk.lstat().st_size > _MAX_IC_SCAN_BYTES:
                        ok = False; break
                    with awk.open("rb") as s:
                        awk_raw = s.read(_MAX_IC_SCAN_BYTES)
                        if b'mode=="ledger"' not in awk_raw or b"INSTALLATION_CONTEXT_LEDGER_TARGET" not in awk_raw:
                            ok = False; break
            if not ok:
                bad.append(pdir.name)
    except (PromotedFootprintOverlayError, OSError):
        return [root_label]
    return bad


def incompatible_installed_plugins(copilot_home: Path) -> list[str]:
    """Return sorted installed plugin names whose bundled reader lacks logical main-marketplace support."""
    return _incompatible_plugins_under(
        copilot_home / "installed-plugins" / PROMOTED_MARKETPLACE_NAME,
        root_label="<installed-plugins>",
    )


def incompatible_mirror_plugins(main_market: Path) -> list[str]:
    """Return sorted mirror plugin names whose bundled reader lacks logical main-marketplace support."""
    return _incompatible_plugins_under(
        main_market / "plugins",
        root_label="<main-marketplace>",
    )


def _canonical_repo(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not (t := raw.strip()):
        return None
    low = t.lower()
    if low.startswith("git:") and ("://" in t[4:] or t[4:].lower().startswith("git@")):
        return _canonical_repo(t[4:])
    if low.startswith("github:"):
        slug = low[7:].strip("/").removesuffix(".git")
        return f"github:{slug}" if re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", slug) else None
    m = re.fullmatch(r"(?:https?://(?:www\.)?github\.com/|ssh://git@github\.com/|git@github\.com:)([a-z0-9._-]+/[a-z0-9._-]+?)(?:\.git)?/?", low)
    if m is not None:
        return f"github:{m.group(1)}"
    bare = low.strip("/")
    if re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", bare):
        slug = bare.removesuffix(".git")
        return f"github:{slug}" if re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", slug) else None
    if "://" in t or t.startswith("git@"):
        trimmed = t.rstrip("/")
        return trimmed[:-4] if trimmed.lower().endswith(".git") else trimmed
    return None


def _read_plain_json(path: Path, *, max_bytes: int) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    try:
        require_plain_ancestors_and_leaf(path, allow_missing=False)
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (PromotedFootprintOverlayError, OSError, UnicodeError, ValueError):
        return None


def _install_source_repo(mroot: Path, doc: Mapping[str, Any]) -> str | None:
    is_rel = doc.get("install_source") or "install-source.json"
    if not isinstance(is_rel, str) or not (is_s := is_rel.strip()) or (is_p := Path(is_s)).is_absolute() or ".." in is_p.parts:
        return None
    gen_root = mroot
    if isinstance(gr := doc.get("generation_dir"), str) and (gs := gr.strip()):
        gp = Path(gs)
        if gp.is_absolute() or ".." in gp.parts or not (gen_root := Path(os.path.abspath(str(mroot / gp)))).is_relative_to(mroot):
            return None
    is_path = Path(os.path.abspath(str(gen_root / is_p)))
    is_doc = _read_plain_json(is_path, max_bytes=1 << 20) if is_path.is_relative_to(mroot) else None
    if not is_doc or is_doc.get("source_commit") != doc.get("source_commit") or is_doc.get("source_tree") != doc.get("source_tree"):
        return None
    sd = is_doc.get("source_descriptor")
    return _canonical_repo(c) if isinstance(sd, dict) and isinstance(c := sd.get("canonical"), str) and c.strip() else None


def _managed_directory_repo(suite_root: Path, raw_path: str | None) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip(): return None
    ck = os.path.normcase(os.path.normpath(os.path.abspath(raw_path)))
    sa = Path(os.path.abspath(str(suite_root)))
    if ck == os.path.normcase(os.path.normpath(os.path.abspath(str(sa / "main-marketplace")))):
        d = _read_plain_json(sa / "main-marketplace-state.json", max_bytes=65536)
        return _canonical_repo(r) if d and isinstance(r := d.get("source_repo"), str) else None
    for mr in (sa, sa / "promoted-footprint"):
        d = _read_plain_json(mr / "promoted-footprint.json", max_bytes=65536)
        if not d or d.get("schema") != "copilot-extensions.promoted-footprint" or d.get("kind") != "local-promotion": continue
        for f in ("marketplace_dir", "persistent_marketplace_dir"):
            if not isinstance(rel := d.get(f), str) or not (rs := rel.strip()) or ".." in Path(rs).parts or Path(rs).is_absolute(): continue
            t = Path(os.path.abspath(str(mr / rs)))
            if t.is_relative_to(mr) and os.path.normcase(os.path.normpath(str(t))) == ck:
                return _canonical_repo(r) if isinstance(r := d.get("source_repo"), str) and r.strip() else _install_source_repo(mr, d)
    return None


def verified_upstream_repo(suite_root: Path, upstream_src: Mapping[str, Any] | None) -> str | None:
    """Resolve the canonical repository locator for ``upstream_src``."""
    if upstream_src is None:
        return "github:thomasmichon/copilot-extensions"
    k = str(upstream_src.get("source", "")).strip().lower()
    if k == "github":
        return _canonical_repo(u if isinstance(u := upstream_src.get("repo"), str) else None)
    if k in ("git", "url"):
        return _canonical_repo(u if isinstance(u := upstream_src.get("url"), str) else None)
    if k in ("directory", "local"):
        return _managed_directory_repo(suite_root, p if isinstance(p := upstream_src.get("path"), str) else None)
    return None


def has_case_equivalent_container_key(doc: Mapping[str, Any]) -> bool:
    return any(isinstance(k, str) and k != "extraKnownMarketplaces" and k.casefold() == "extraknownmarketplaces" for k in doc)


def profile_dir_id(copilot_home: Path) -> list[int] | None:
    try:
        st = copilot_home.lstat()
        return [int(st.st_dev), int(st.st_ino)] if stat.S_ISDIR(st.st_mode) and st.st_ino != 0 else None
    except OSError:
        return None


def is_valid_profile_dir_id(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(type(x) is int and x >= 0 for x in value) and value[1] != 0


def can_settle_pending_uncreated(entry: Mapping[str, Any], copilot_home: Path) -> bool:
    if not (bool(entry.get("pending")) and not bool(entry.get("had_prior")) and not bool(entry.get("existed_before", True))):
        return False
    rec_id = entry.get("profile_dir_id")
    return is_valid_profile_dir_id(rec_id) and profile_dir_id(copilot_home) == rec_id


def has_case_equivalent_marketplace_key(marketplaces: Mapping[str, Any]) -> bool:
    target = PROMOTED_MARKETPLACE_NAME.casefold()
    return any(isinstance(k, str) and k != PROMOTED_MARKETPLACE_NAME and k.casefold() == target for k in marketplaces)


def missing_prior_directory(had_prior: bool, prior_value: Any) -> str | None:
    if not had_prior or not isinstance(prior_value, dict):
        return None
    src = prior_value.get("source")
    if not isinstance(src, dict) or str(src.get("source", "")).strip().lower() not in {"directory", "local"}:
        return None
    raw_p = src.get("path")
    if not isinstance(raw_p, str) or not raw_p.strip():
        return None
    cand = Path(raw_p)
    try:
        require_plain_ancestors_and_leaf(cand, allow_missing=False)
        return None if cand.is_dir() else raw_p
    except (PromotedFootprintOverlayError, OSError):
        return raw_p


def mirror_repo_matches_upstream(suite_root: Path, upstream_src: Mapping[str, Any] | None) -> bool:
    data = _read_plain_json(suite_root / "main-marketplace-state.json", max_bytes=65536)
    if not data or not isinstance(rr := data.get("source_repo"), str) or not rr.strip():
        return False
    mc, exp = _canonical_repo(rr), verified_upstream_repo(suite_root, upstream_src)
    return mc is not None and exp is not None and mc == exp
