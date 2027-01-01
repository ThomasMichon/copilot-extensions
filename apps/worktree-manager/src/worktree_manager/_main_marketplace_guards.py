"""Binding, rollback-ledger, and payload-compatibility guards for ``main-marketplace`` sync."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from . import promoted_footprint

_DEFAULT_REPO = "github:thomasmichon/copilot-extensions"
_WIN_LOCK_OFFSET = 1 << 30
_MAX_IC_SCAN_BYTES = 512 * 1024
_INTERRUPTED_MARKER = ".local-promotion-in-progress.json"
_READER_FILES = ("_installation_context_deployment.py", "installation_context.py", "installation-context.sh", "json-query.awk")


class MirrorSyncDeferredError(promoted_footprint.PromotedFootprintError):
    """Raised when Manager leaves ``main-marketplace`` unchanged to protect stamped profiles."""


def canonical_repo(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not (text := raw.strip()):
        return None
    low = text.lower()
    if low.startswith("git:") and ("://" in text[4:] or text[4:].lower().startswith("git@")):
        return canonical_repo(text[4:])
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
    if "://" in text or text.startswith("git@"):
        trimmed = text.rstrip("/")
        return trimmed[:-4] if trimmed.lower().endswith(".git") else trimmed
    return None


def _install_source_repo(mroot: Path, doc: Mapping[str, Any]) -> str | None:
    from . import _promoted_user_settings_rollback as rb

    is_rel = doc.get("install_source") or "install-source.json"
    if not isinstance(is_rel, str) or not is_rel.strip():
        return None
    is_p = Path(is_rel.strip())
    if is_p.is_absolute() or ".." in is_p.parts:
        return None
    gen_root = mroot
    gen_rel = doc.get("generation_dir")
    if isinstance(gen_rel, str) and gen_rel.strip():
        gp = Path(gen_rel.strip())
        if gp.is_absolute() or ".." in gp.parts:
            return None
        cand_gen = Path(os.path.abspath(str(mroot / gp)))
        if not cand_gen.is_relative_to(mroot):
            return None
        gen_root = cand_gen
    is_path = Path(os.path.abspath(str(gen_root / is_p)))
    if not is_path.is_relative_to(mroot) or not os.path.lexists(is_path):
        return None
    try:
        rb._require_plain_ancestors_and_leaf(is_path, allow_missing=False)
        st = is_path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1 << 20:
            return None
        is_doc = json.loads(is_path.read_text(encoding="utf-8"))
    except (rb.UserSettingsRollbackError, OSError, UnicodeError, ValueError):
        return None
    if (
        not isinstance(is_doc, dict)
        or is_doc.get("source_commit") != doc.get("source_commit")
        or is_doc.get("source_tree") != doc.get("source_tree")
    ):
        return None
    sd = is_doc.get("source_descriptor")
    if isinstance(sd, dict) and isinstance(canon := sd.get("canonical"), str) and canon.strip():
        return canonical_repo(canon)
    return None


def _managed_directory_repo(suite_root: Path, raw_path: str | None) -> str | None:
    """Return canonical repository provenance for a verified managed directory, or ``None`` if absent."""
    from . import _promoted_user_settings_rollback as rb

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cand_key = rb._normalize_settings_key(Path(raw_path))
    suite_abs = Path(os.path.abspath(str(suite_root)))
    if cand_key == rb._normalize_settings_key(suite_abs / "main-marketplace"):
        sp = suite_abs / "main-marketplace-state.json"
        if os.path.lexists(sp):
            try:
                rb._require_plain_ancestors_and_leaf(sp, allow_missing=False)
                st = sp.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_size <= 65536:
                    doc = json.loads(sp.read_text(encoding="utf-8"))
                    if isinstance(doc, dict):
                        return canonical_repo(doc.get("source_repo") if isinstance(doc.get("source_repo"), str) else None)
            except (rb.UserSettingsRollbackError, OSError, UnicodeError, ValueError):
                return None
        return None
    for mroot in (suite_abs, suite_abs / "promoted-footprint"):
        mp = mroot / "promoted-footprint.json"
        if not os.path.lexists(mp):
            continue
        try:
            rb._require_plain_ancestors_and_leaf(mp, allow_missing=False)
            st = mp.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
                continue
            doc = json.loads(mp.read_text(encoding="utf-8"))
        except (rb.UserSettingsRollbackError, OSError, UnicodeError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("schema") != "copilot-extensions.promoted-footprint" or doc.get("kind") != "local-promotion":
            continue
        for field in ("marketplace_dir", "persistent_marketplace_dir"):
            rel = doc.get(field)
            if not isinstance(rel, str) or not rel.strip() or ".." in Path(rel.strip()).parts or Path(rel.strip()).is_absolute():
                continue
            target = Path(os.path.abspath(str(mroot / rel.strip())))
            if target.is_relative_to(mroot) and rb._normalize_settings_key(target) == cand_key:
                raw_repo = doc.get("source_repo")
                if isinstance(raw_repo, str) and raw_repo.strip():
                    return canonical_repo(raw_repo)
                return _install_source_repo(mroot, doc)
    return None


def ledger_stat_token(suite_root: Path) -> tuple[bool, int, int, int, int]:
    from . import _promoted_user_settings_rollback as rb

    ledger = rb.user_ledger_path(suite_root)
    if not os.path.lexists(ledger):
        return (False, 0, 0, 0, 0)
    try:
        rb._require_plain_ancestors_and_leaf(ledger, allow_missing=False)
        st = ledger.lstat()
    except FileNotFoundError:
        return (False, 0, 0, 0, 0)
    except (OSError, rb.UserSettingsRollbackError) as exc:
        raise MirrorSyncDeferredError(f"Cannot verify rollback ledger {ledger}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_size > rb.MAX_LEDGER_BYTES:
        raise MirrorSyncDeferredError(f"Invalid or oversized rollback ledger {ledger}")
    return (True, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _live_settings_matches_target(settings_path: Path, tnorm: str) -> bool:
    """Return True unless ``settings_path`` exists and clearly does not point to ``tnorm``."""
    from . import _promoted_user_settings_rollback as rb

    try:
        _, live, ex = rb._read_settings_bounded(settings_path)
        if not ex:
            return True
        mps = live.get("extraKnownMarketplaces")
        d = mps.get("copilot-extensions") if isinstance(mps, dict) else None
        ls = d.get("source") if isinstance(d, dict) else None
        return (
            isinstance(d, dict) and set(d) == {"source"} and isinstance(ls, dict)
            and set(ls) <= {"source", "path", "ref"} and ls.get("ref") in (None, "")
            and ls.get("source") in ("directory", "local") and isinstance(lp := ls.get("path"), str)
            and rb._normalize_settings_key(Path(lp)) == tnorm
        )
    except Exception:  # noqa: BLE001
        return True


def pending_profiles_became_stamped(
    target: Path, pending_paths: list[Path], *, deadline: float | None = None,
) -> bool:
    """Recheck previously-skipped pending profiles under the exclusive mirror lock."""
    from . import _promoted_user_settings_rollback as rb

    tnorm = rb._normalize_settings_key(target)
    for sp in pending_paths:
        if deadline is not None and time.monotonic() >= deadline:
            raise MirrorSyncDeferredError(
                "Timed out rechecking pending Copilot profiles before main-marketplace sync; "
                "leaving existing mirror unchanged"
            )
        if _live_settings_matches_target(sp, tnorm):
            return True
    return False


def inspect_bound_profiles(
    suite_root: Path, target: Path, *, deadline: float | None = None, pending_out: list[Path] | None = None,
) -> tuple[tuple[bool, int, int, int, int], bool, set[str]]:
    from . import _promoted_user_settings_rollback as rb

    entries: dict[str, Any] = {}
    token: tuple[bool, int, int, int, int] = (False, 0, 0, 0, 0)
    for _ in range(2):
        token = ledger_stat_token(suite_root)
        if not token[0]:
            return (token, False, set())
        try:
            entries = rb._read_ledger_entries_unlocked(suite_root)
        except FileNotFoundError:
            return ((False, 0, 0, 0, 0), False, set())
        except Exception as exc:  # noqa: BLE001
            raise MirrorSyncDeferredError(f"Cannot read Copilot-bound rollback ledger: {exc}") from exc
        if ledger_stat_token(suite_root) == token:
            break
    else:
        raise MirrorSyncDeferredError("Copilot-bound rollback ledger changed concurrently")
    tnorm, has_stamped, repos = rb._normalize_settings_key(target), False, set()
    for e in entries.values():
        if deadline is not None and time.monotonic() >= deadline:
            raise MirrorSyncDeferredError(
                "Timed out verifying Copilot-bound profiles before main-marketplace sync; "
                "leaving existing mirror unchanged"
            )
        if not isinstance(e, dict) or not isinstance(rsp := e.get("settings_path"), str) or not rsp.strip():
            continue
        stamped = any(
            isinstance(v := e.get(f), dict) and isinstance(s := v.get("source"), dict)
            and str(s.get("source", "")).strip().lower() in ("directory", "local")
            and isinstance(p := s.get("path"), str) and rb._normalize_settings_key(Path(p)) == tnorm
            for f in (("stamped_value", "pending_stamped_value") if e.get("pending") else ("stamped_value",))
        )
        if not stamped:
            continue
        sp = Path(rsp)
        if not _live_settings_matches_target(sp, tnorm):
            if e.get("pending") and pending_out is not None:
                pending_out.append(sp)
            continue
        has_stamped = True
        exp = _expected_entry_repo(suite_root, e)
        if exp is None:
            raise MirrorSyncDeferredError(
                f"Cannot verify expected repository provenance for Copilot-bound profile {rsp!r}; "
                "leaving existing mirror unchanged"
            )
        repos.add(exp)
    return (token, has_stamped, repos)


def incompatible_archive_plugins(src_dirs: set[Path], src_files: dict[Path, tuple[bytes, bool]]) -> list[str]:
    ic = {p.parts[1] for p in (*src_dirs, *src_files) if len(p.parts) >= 4 and p.parts[0] == "plugins" and p.parts[2:4] == ("scripts", "installation-context")}
    bad: list[str] = []
    for name in sorted(ic):
        r = Path("plugins", name, "scripts", "installation-context")
        dep, mono, sh, awk = (
            r / "_installation_context_deployment.py",
            r / "installation_context.py",
            r / "installation-context.sh",
            r / "json-query.awk",
        )
        ok = True
        if dep in src_files:
            ok = b"_logical_standing_main_source" in src_files[dep][0]
        elif mono in src_files:
            ok = b"_logical_standing_main_source" in src_files[mono][0]
        if ok and sh in src_files:
            if (
                b"resolve_standing_main_logical_source" not in src_files[sh][0]
                or awk not in src_files
                or b'mode=="ledger"' not in src_files[awk][0]
                or b"INSTALLATION_CONTEXT_LEDGER_TARGET" not in src_files[awk][0]
            ):
                ok = False
        if not ok:
            bad.append(name)
    return bad


def check_mirror_binding(
    root: Path, target: Path, source_repo: str | None, *, deadline: float | None = None,
    incompat: list[str] | None = None, pending_out: list[Path] | None = None,
) -> tuple[tuple[bool, int, int, int, int], bool]:
    token, has_stamped, expected = inspect_bound_profiles(root, target, deadline=deadline, pending_out=pending_out)
    if expected:
        inc = canonical_repo(source_repo)
        if source_repo is None or inc is None or any(inc != exp for exp in expected):
            raise MirrorSyncDeferredError(
                f"Refusing to refresh Copilot-bound mirror from mismatched repository {source_repo!r} "
                f"(expected {', '.join(sorted(expected))}); reconcile or roll back user settings first"
            )
    if has_stamped and incompat:
        raise MirrorSyncDeferredError(
            f"Refusing to replace Copilot-bound mirror with older payloads lacking upstream-identity support "
            f"({', '.join(incompat)}); leave mirror in place or restore user settings first"
        )
    return token, has_stamped


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400)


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
    """Hold the shared reader lock on ``.<name>.rw.lock`` while verifying and restamping."""
    from . import _promoted_user_settings_rollback as rb

    target = Path(main_market).absolute()
    rb._require_plain_ancestors_and_leaf(target, allow_missing=False)
    lp = target.parent / f".{target.name}.rw.lock"
    rb._require_plain_ancestors_and_leaf(lp, allow_missing=True)
    lp.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise rb.UserSettingsRollbackError(f"Failed to open mirror read lease {lp}: {exc}") from exc
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise rb.UserSettingsRollbackError(f"Mirror read lease is not a regular file: {lp}")
        while not _shared_mirror_lock_op(fd, unlock=False):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise rb.UserSettingsRollbackError(f"Timed out waiting for mirror read lease: {lp}")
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
    return (_stat_token(copilot_home / "config.json"), _stat_token(ir), _stat_token(ir / "copilot-extensions"))


def installed_plugins_dir_fingerprint(
    copilot_home: Path,
) -> tuple[bool, int, int, tuple[tuple[str, int, int, int, int], ...]]:
    """Stat-only fingerprint of installed plugin dirs and reader files (outside locks only)."""
    idir = copilot_home / "installed-plugins" / "copilot-extensions"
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


def user_local_declaration_state(copilot_home: Path) -> tuple[str, str | None]:
    """Inspect ``<copilot_home>/settings.local.json`` for conflicting ``copilot-extensions`` entries.

    Returns ``("none", None)``, ``("operator_edit", None)``, or ``("error", detail)``.
    """
    from . import _promoted_user_settings_rollback as rb

    local_path = copilot_home / "settings.local.json"
    if not os.path.lexists(local_path):
        return "none", None
    try:
        _prefix, existing, existed = rb._read_settings_bounded(local_path)
    except (rb.UserSettingsRollbackError, OSError, RecursionError) as exc:
        return "error", f"Cannot verify user settings.local.json ({local_path}): {exc}"
    if not existed:
        return "none", None
    if any(k != "extraKnownMarketplaces" and k.lower() == "extraknownmarketplaces" for k in existing):
        return "operator_edit", None
    if "extraKnownMarketplaces" not in existing:
        return "none", None
    raw_mps = existing.get("extraKnownMarketplaces")
    if not isinstance(raw_mps, dict):
        return "error", f"extraKnownMarketplaces must be a JSON object in {local_path}"
    if any(k != "copilot-extensions" and k.lower() == "copilot-extensions" for k in raw_mps):
        return "operator_edit", None
    if "copilot-extensions" in raw_mps:
        return "operator_edit", None
    return "none", None


def incompatible_plugins_under(
    plugins_root: Path, *, root_label: str, deadline: float | None = None,
) -> list[str]:
    """Return sorted plugin names under ``plugins_root`` lacking logical main-marketplace support."""
    from . import _promoted_user_settings_rollback as rb

    if deadline is not None and time.monotonic() >= deadline:
        raise rb.UserSettingsRollbackError(f"Timed out waiting for plugin compatibility scan: {plugins_root}")
    if not os.path.lexists(plugins_root):
        return []
    bad: list[str] = []
    try:
        rb._require_plain_ancestors_and_leaf(plugins_root, allow_missing=False)
        if not plugins_root.is_dir():
            return [root_label]
        for pdir in sorted(plugins_root.iterdir(), key=lambda p: p.name):
            if deadline is not None and time.monotonic() >= deadline:
                raise rb.UserSettingsRollbackError(f"Timed out waiting for plugin compatibility scan: {plugins_root}")
            if _is_link_or_reparse(pdir):
                bad.append(pdir.name)
                continue
            if not pdir.is_dir():
                continue
            ic = pdir / "scripts" / "installation-context"
            if not os.path.lexists(ic):
                continue
            if _is_link_or_reparse(ic) or not ic.is_dir():
                bad.append(pdir.name)
                continue
            dep, mono, sh = (
                ic / "_installation_context_deployment.py",
                ic / "installation_context.py",
                ic / "installation-context.sh",
            )
            py_reader = dep if os.path.lexists(dep) else (mono if os.path.lexists(mono) else None)
            checks: list[tuple[Path, str, bool]] = []
            if py_reader is not None:
                checks.append((py_reader, "_logical_standing_main_source", False))
            if os.path.lexists(sh):
                checks.append((sh, "resolve_standing_main_logical_source", True))
            ok = True
            for c, mk, needs_awk in checks:
                if _is_link_or_reparse(c) or not c.is_file() or c.lstat().st_size > _MAX_IC_SCAN_BYTES:
                    ok = False
                    break
                with c.open("rb") as s:
                    if mk.encode("ascii") not in s.read(_MAX_IC_SCAN_BYTES):
                        ok = False
                        break
                if needs_awk:
                    awk = ic / "json-query.awk"
                    if not os.path.lexists(awk) or _is_link_or_reparse(awk) or not awk.is_file() or awk.lstat().st_size > _MAX_IC_SCAN_BYTES:
                        ok = False
                        break
                    with awk.open("rb") as s:
                        awk_raw = s.read(_MAX_IC_SCAN_BYTES)
                        if b'mode=="ledger"' not in awk_raw or b"INSTALLATION_CONTEXT_LEDGER_TARGET" not in awk_raw:
                            ok = False
                            break
            if not ok:
                bad.append(pdir.name)
    except rb.UserSettingsRollbackError as exc:
        if "Timed out waiting for" in str(exc):
            raise
        return [root_label]
    except OSError:
        return [root_label]
    return bad


def _expected_entry_repo(suite_root: Path, entry: Mapping[str, Any]) -> str | None:
    if isinstance(ur := entry.get("upstream_repo"), str) and ur.strip():
        return canonical_repo(ur)
    us = entry.get("upstream_source")
    so: Any = (
        us
        if isinstance(us, dict)
        else (entry.get("prior_value", {}).get("source") if entry.get("had_prior") and isinstance(entry.get("prior_value"), dict) else None)
    )
    if so is None:
        return _DEFAULT_REPO if entry.get("had_prior") is False else None
    if not isinstance(so, dict):
        return None
    k = str(so.get("source", "")).strip().lower()
    if k in ("directory", "local"):
        return _managed_directory_repo(suite_root, p if isinstance(p := so.get("path"), str) else None)
    if k == "github":
        return canonical_repo(u if isinstance(u := so.get("repo"), str) else None)
    if k in ("git", "url"):
        return canonical_repo(u if isinstance(u := so.get("url"), str) else None)
    return None


def verify_mirror_for_restamp(
    suite_root: Path,
    stamped_value: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    deadline: float | None = None,
) -> str | None:
    """Verify ``main-marketplace`` existence, promoted-footprint validity, provenance, and mirror plugins."""
    from . import _promoted_user_settings_rollback as rb

    main_market = suite_root / "main-marketplace"
    src = stamped_value.get("source")
    if (
        not isinstance(src, dict)
        or str(src.get("source", "")).strip().lower() not in ("directory", "local")
        or not isinstance(raw_p := src.get("path"), str)
        or not raw_p.strip()
        or rb._normalize_settings_key(Path(raw_p)) != rb._normalize_settings_key(main_market)
    ):
        return f"Rollback undo stamp target does not match standing main-marketplace: {stamped_value!r}"
    if deadline is not None and time.monotonic() >= deadline:
        raise rb.UserSettingsRollbackError(f"Timed out waiting for promoted marketplace validation: {main_market}")
    if os.path.lexists(main_market / _INTERRUPTED_MARKER):
        return f"Standing main-marketplace has an interrupted promotion marker: {main_market}"
    try:
        promoted_footprint._validate_marketplace_directory(main_market, content_root=main_market)
        promoted_footprint._validate_pipeline_state(
            promoted_footprint._read_ordinary_json(
                main_market / promoted_footprint.PIPELINE_STATE_PATH,
                label=promoted_footprint.PIPELINE_STATE_PATH,
            )
        )
    except (promoted_footprint.PromotedFootprintError, OSError) as exc:
        return f"Standing main-marketplace failed promoted-marketplace validation: {exc}"
    state_path = suite_root / "main-marketplace-state.json"
    if not os.path.lexists(state_path):
        return f"Standing main-marketplace lacks repository provenance state: {state_path}"
    try:
        rb._require_plain_ancestors_and_leaf(state_path, allow_missing=False)
        st = state_path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return f"Standing main-marketplace state file is invalid or oversized: {state_path}"
        state_data = json.loads(state_path.read_text(encoding="utf-8"))
    except (rb.UserSettingsRollbackError, OSError, UnicodeError, ValueError) as exc:
        return f"Standing main-marketplace state could not be verified: {exc}"
    mirror_repo = canonical_repo(state_data.get("source_repo") if isinstance(state_data, dict) else None)
    expected_repo = _expected_entry_repo(suite_root, entry)
    if mirror_repo is None or expected_repo is None or mirror_repo != expected_repo:
        return (
            f"Standing main-marketplace repository ({mirror_repo or 'unknown'}) does not match "
            f"recorded upstream ({expected_repo or 'unknown'})"
        )
    bad_mirror = incompatible_plugins_under(
        main_market / "plugins", root_label="<main-marketplace>", deadline=deadline,
    )
    if bad_mirror:
        return f"Standing main-marketplace contains incompatible plugin payloads: {', '.join(bad_mirror)}"
    return None


def verify_profile_cache_for_restamp(copilot_home: Path, *, deadline: float | None = None) -> str | None:
    """Verify cached plugin readers in ``copilot_home`` (call outside ``settings.json.lock``)."""
    bad_cache = incompatible_plugins_under(
        copilot_home / "installed-plugins" / "copilot-extensions",
        root_label="<installed-plugins>",
        deadline=deadline,
    )
    if bad_cache:
        return f"Profile contains incompatible cached plugin payloads: {', '.join(bad_cache)}"
    return None


def mirror_ready_for_restamp(
    suite_root: Path,
    stamped_value: Mapping[str, Any],
    entry: Mapping[str, Any],
    copilot_home: Path,
    *,
    deadline: float | None = None,
) -> str | None:
    """Return ``None`` when ``main-marketplace`` and profile cache are compatible for restamping."""
    issue = verify_mirror_for_restamp(suite_root, stamped_value, entry, deadline=deadline)
    if issue is not None:
        return issue
    return verify_profile_cache_for_restamp(copilot_home, deadline=deadline)


def validate_marketplace_entries(
    dirs: set[Path], files: dict[Path, tuple[bytes, bool]],
) -> None:
    """Validate extracted marketplace tar entries in memory using the same rules as _validate_marketplace_directory."""
    if Path(".changefiles") in dirs or Path(".changefiles") in files or any(
        p.parts and p.parts[0] == ".changefiles" for p in (*dirs, *files)
    ):
        raise promoted_footprint.PromotedFootprintError(
            "Refusing to publish raw source tree (.changefiles present) to main-marketplace"
        )
    manifest_key = next(
        (Path(*PurePosixPath(rel).parts) for rel in promoted_footprint._MARKETPLACE_JSON_CANDIDATES
         if Path(*PurePosixPath(rel).parts) in files or Path(*PurePosixPath(rel).parts) in dirs),
        None,
    )
    if manifest_key is None:
        raise promoted_footprint.PromotedFootprintError(
            "Promoted-footprint marketplace directory is missing marketplace.json"
        )
    if manifest_key not in files:
        raise promoted_footprint.PromotedFootprintError(
            f"marketplace.json must be an ordinary regular file: {manifest_key}"
        )
    raw_manifest = files[manifest_key][0]
    if len(raw_manifest) > promoted_footprint.MAX_METADATA_BYTES:
        raise promoted_footprint.PromotedFootprintError(
            "marketplace.json exceeds its 1 MiB metadata budget"
        )
    try:
        parsed = json.loads(
            raw_manifest.decode("utf-8"),
            object_pairs_hook=promoted_footprint._unique_object_pairs,
        )
    except (UnicodeError, ValueError) as exc:
        raise promoted_footprint.PromotedFootprintError(
            f"Promoted-footprint marketplace.json is invalid JSON: {exc}"
        ) from exc
    plugins = parsed.get("plugins") if isinstance(parsed, dict) else None
    if not isinstance(plugins, list) or not plugins:
        raise promoted_footprint.PromotedFootprintError(
            "Promoted-footprint marketplace.json must declare a non-empty plugins list"
        )
    for index, entry in enumerate(plugins):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugins[{index}] is malformed"
            )
        raw_source = entry.get("source")
        if (
            not isinstance(raw_source, str) or not raw_source or raw_source != raw_source.strip()
            or raw_source.startswith(("/", "\\")) or "\\" in raw_source or ":" in raw_source
        ):
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} lacks a valid relative source"
            )
        source_rel = PurePosixPath(raw_source)
        parts = tuple(part for part in source_rel.parts if part != ".")
        if source_rel.is_absolute() or any(part == ".." for part in source_rel.parts) or not parts:
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} escapes marketplace root"
            )
        plugin_rel = Path(*parts)
        if plugin_rel not in dirs:
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace is missing plugin directory for {entry['name']!r}"
            )
        if not any(
            plugin_rel.joinpath(*PurePosixPath(rel).parts) in files
            for rel in promoted_footprint._PLUGIN_JSON_CANDIDATES
        ):
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace plugin {entry['name']!r} is missing plugin.json"
            )
