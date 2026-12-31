"""Private diagnostic filesystem access, not installation or lease authority."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING, Any, Callable, Mapping, cast

if TYPE_CHECKING:
    import ctypes

PathInput = str | os.PathLike[str]


def ordinary(path: PathInput) -> None:
    p = Path(path)
    for item in (p, *p.parents):
        if os.path.lexists(item):
            v = item.lstat()
            if stat.S_ISLNK(v.st_mode) or getattr(v, "st_file_attributes", 0) & 0x400:
                raise ValueError("diagnostic paths must not contain links or reparse points")


def _native(path: PathInput) -> str:
    v = os.path.abspath(path)
    return v if v.startswith("\\\\?\\") else ("\\\\?\\UNC\\" + v[2:] if v.startswith("\\\\") else "\\\\?\\" + v)


class WindowsPrivacy:
    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        c: Any = ctypes
        self.c, self.w = c, w
        k = self.kernel = c.WinDLL("kernel32", use_last_error=True)
        s = self.security = c.WinDLL("advapi32", use_last_error=True)

        class Attributes(ctypes.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]

        class AclInfo(ctypes.Structure):
            _fields_ = [("count", w.DWORD), ("used", w.DWORD), ("free", w.DWORD)]

        self.Attributes, self.AclInfo = Attributes, AclInfo
        P, L, D, B, H, S = c.POINTER, w.LPVOID, w.DWORD, w.BOOL, w.HANDLE, w.LPCWSTR
        for dll, name, args, res in (
            (k, "GetCurrentProcess", [], H), (k, "CloseHandle", [H], B), (k, "LocalFree", [L], L),
            (k, "CreateDirectoryW", [S, P(Attributes)], B),
            (k, "CreateFileW", [S, D, D, P(Attributes), D, D, H], H),
            (s, "OpenProcessToken", [H, D, P(H)], B),
            (s, "GetTokenInformation", [H, c.c_int, L, D, P(D)], B),
            (s, "ConvertSidToStringSidW", [L, P(w.LPWSTR)], B),
            (s, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [S, D, P(L), L], B),
            (s, "GetSecurityInfo", [H, c.c_int, D, P(L), L, P(L), L, P(L)], D),
            (s, "GetSecurityDescriptorControl", [L, P(w.WORD), P(D)], B),
            (s, "GetAclInformation", [L, L, D, c.c_int], B), (s, "GetAce", [L, D, P(L)], B),
        ):
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, res
        def _err() -> OSError:
            return cast(OSError, c.WinError(c.get_last_error()))
        self._err = _err
        token = H()
        if not s.OpenProcessToken(k.GetCurrentProcess(), 8, c.byref(token)):
            raise _err()
        try:
            size = D()
            s.GetTokenInformation(token, 1, None, 0, c.byref(size))
            if c.get_last_error() != 122 or not 0 < size.value <= 65536:
                raise OSError("diagnostic TokenUser could not be read")
            buf = c.create_string_buffer(size.value)
            if not s.GetTokenInformation(token, 1, buf, size, c.byref(size)):
                raise _err()
            self.account = self.sid(c.cast(buf, P(L)).contents.value)
        finally:
            k.CloseHandle(token)

    def sid(self, ptr: int | ctypes.c_void_p | None) -> str | None:
        c, w = self.c, self.w
        txt = w.LPWSTR()
        if not self.security.ConvertSidToStringSidW(ptr, c.byref(txt)):
            raise self._err()
        try:
            return cast(str | None, txt.value)
        finally:
            self.kernel.LocalFree(c.cast(txt, w.LPVOID))

    def descriptor(self) -> ctypes.c_void_p:
        c, w = self.c, self.w
        d = w.LPVOID()
        if not self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"O:{self.account}D:P(A;OICI;FA;;;{self.account})", 1, c.byref(d), None,
        ):
            raise self._err()
        return cast("ctypes.c_void_p", d)

    def validate(self, h: int, is_dir: bool) -> None:
        c, w, s, k = self.c, self.w, self.security, self.kernel
        o, d, sd = w.LPVOID(), w.LPVOID(), w.LPVOID()
        if code := s.GetSecurityInfo(h, 1, 5, c.byref(o), None, c.byref(d), None, c.byref(sd)):
            raise c.WinError(code)
        try:
            if not o or self.sid(o) != self.account or not d:
                raise PermissionError("diagnostics require TokenUser ownership and a private DACL")
            ctrl, rev = w.WORD(), w.DWORD()
            if not s.GetSecurityDescriptorControl(sd, c.byref(ctrl), c.byref(rev)):
                raise self._err()
            if is_dir and not ctrl.value & 0x1000:
                raise PermissionError("diagnostic directory DACL must be protected")
            info = self.AclInfo()
            if not s.GetAclInformation(d, c.byref(info), c.sizeof(info), 2):
                raise self._err()
            acc = 0
            for idx in range(info.count):
                ace = w.LPVOID()
                if not s.GetAce(d, idx, c.byref(ace)):
                    raise self._err()
                kind, flags = c.string_at(ace, 2)
                if kind != 0 or flags & 8 or self.sid(ace.value + 8) != self.account:
                    raise PermissionError("diagnostic DACL permits a foreign or unsupported ACE")
                acc |= c.cast(ace.value + 4, c.POINTER(w.DWORD)).contents.value
            if acc & 0x1F01FF != 0x1F01FF:
                raise PermissionError("diagnostic DACL must grant TokenUser full access")
        finally:
            k.LocalFree(sd)

    def mkdir(self, path: PathInput) -> None:
        c, k, d = self.c, self.kernel, self.descriptor()
        try:
            a = self.Attributes(c.sizeof(self.Attributes), d, False)
            if not k.CreateDirectoryW(_native(path), c.byref(a)) and c.get_last_error() != 183:
                raise self._err()
        finally:
            k.LocalFree(d)
        h = k.CreateFileW(_native(path), 0x20000, 7, None, 3, 0x2200000, None)
        if h == c.c_void_p(-1).value:
            raise self._err()
        try:
            self.validate(h, True)
        finally:
            k.CloseHandle(h)

    def open(self, path: PathInput, create: bool) -> int:
        import msvcrt

        c, k, d = self.c, self.kernel, (self.descriptor() if create else None)
        try:
            a = self.Attributes(c.sizeof(self.Attributes), d, False) if create else None
            h = k.CreateFileW(
                _native(path), 0xC0020000 if create else 0x80020000, 7,
                c.byref(a) if a else None, 1 if create else 3, 0x200080, None,
            )
        finally:
            if d:
                k.LocalFree(d)
        if h == c.c_void_p(-1).value:
            raise self._err()
        try:
            self.validate(h, False)
            return cast(Callable[[int, int], int], getattr(msvcrt, "open_osfhandle"))(
                h, (os.O_RDWR if create else os.O_RDONLY) | getattr(os, "O_BINARY"),
            )
        except BaseException:
            k.CloseHandle(h)
            raise


_windows: WindowsPrivacy | None = None


def windows() -> WindowsPrivacy:
    global _windows
    if _windows is None:
        _windows = WindowsPrivacy()
    return _windows


def _posix_private(value: os.stat_result, label: str) -> None:
    if os.name != "nt" and (value.st_uid != cast(Callable[[], int], getattr(os, "getuid"))() or value.st_mode & 0o077):
        raise PermissionError(label)


def private_directory(path: PathInput, create: bool = False) -> Path:
    p = Path(path)
    ordinary(p)
    if os.name == "nt":
        if not create and not p.is_dir():
            raise PermissionError("diagnostic directory is unavailable")
        windows().mkdir(p)
    elif create:
        p.mkdir(mode=0o700, exist_ok=True)
    v = p.lstat()
    if not stat.S_ISDIR(v.st_mode):
        raise PermissionError("diagnostics require an ordinary directory")
    _posix_private(v, "diagnostics require a user-owned 0700 directory")
    ordinary(p)
    return p


def open_file(path: PathInput, create: bool = False) -> int:
    p = Path(path)
    ordinary(p)
    before = None if create else p.lstat()
    fd = windows().open(p, create) if os.name == "nt" else os.open(
        p, (os.O_RDWR | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0), 0o600,
    )
    try:
        v = os.fstat(fd)
        ordinary(p)
        n = p.lstat()
        if (not stat.S_ISREG(v.st_mode) or v.st_nlink != 1 or (v.st_dev, v.st_ino) != (n.st_dev, n.st_ino)
                or (before is not None and (before.st_dev, before.st_ino) != (v.st_dev, v.st_ino))):
            raise PermissionError("diagnostic file identity is not ordinary and exclusive")
        _posix_private(v, "diagnostic files require user-only access")
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_caller_stderr(path: Path, text: str, *, tail: bool) -> None:
    data = (text + "\n").encode("utf-8") if tail else (text[:4096] + "\n").encode("utf-8")
    if tail and len(data) > 4096:
        data = data[-4097:].partition(b"\n")[2]
    with os.fdopen(open_file(path, True), "wb") as handle:
        handle.write(data)


def _tail_record_is_blank(r: str) -> bool:
    return not r.replace("\ufffd", "").strip()


def stderr_tail_records(text: str, split_header: re.Pattern[str]) -> str:
    recs = iter(text.split("\n"))
    first = next((r for r in recs if not _tail_record_is_blank(r)), "")
    c = "".join(first.casefold().split()).lstrip("\ufffd")
    omit = split_header.search(first) is not None or (
        bool(c) and any(m.endswith(c) for m in ("authorization:", "http.extraheader=", "bea" + "rer", "ba" + "sic"))
    )
    kept = []
    for r in recs:
        if omit and _tail_record_is_blank(r):
            continue
        hdr = split_header.search(r) is not None
        if not (omit or hdr):
            kept.append(r)
        omit = hdr
    return "\n".join(kept)


_WHEEL_PHASE = re.compile(
    r"(?m)^Source wheel phase: phase="
    r"(source-selection|retention|payload-snapshot|preparation|acquisition|offline)"
    r" state=(starting|completed|failed)\b"
)
_INST_PHASE = re.compile(r"^Installer phase: ([a-z][a-z0-9-]{0,63})$")
_CRED = re.compile(r"\b(?:authorization|http\.extraheader|" + "bea" + "rer|" + "ba" + r"sic)\b", re.I)
_SKIP_LINE = re.compile(
    r"^(?:\[(?:invocation|sensitive|oversized) diagnostic record omitted\]"
    r"|Traceback \(most recent call last\):\s*"
    r"|\*\*\*|[~^\s]+)$",
    re.I,
)
_TB_FRAME = re.compile(r'^\s+File "[^"]+", line \d+, in .+$')
_CARET = re.compile(r"^[~^\s]+$")
_HTTP_URL = re.compile(r"""\bhttps?://[^\s"'<>|{}\[\]]+""", re.I)
_SAFE_URL = re.compile(r"^https?://[A-Za-z0-9._-]+(?::\d{1,5})?(?:/[A-Za-z0-9._~-]*)*$", re.I)
_QP = r"(?:(?:\\\\\?\\)?[A-Za-z]:[/\\]|(?:~|\.{1,2})[/\\]|[/\\][^\s\"'<>|])"
_QPATH = re.compile(rf'''(?:"{_QP}[^"]*"|'{_QP}[^']*')''')
_UPATH = re.compile(
    r"(?:\\\\\?\\|(?<![A-Za-z0-9_]))[A-Za-z]:[/\\][^\s\"'<>|,)(\]]+"
    r"|(?<![A-Za-z0-9_.-])(?:~|\.{1,2})?[/\\][^\s\"'<>|,)(\]]+"
)
_LEAK_PATH = re.compile(r"[/\\]|<path>\w")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _extract_safe_lines(lines: list[str]) -> list[str]:
    kept: list[str] = []
    sk = False
    for idx, line in enumerate(lines):
        if _TB_FRAME.match(line):
            sk = True
            continue
        if sk:
            sk = False
            if line[:1] in " \t":
                continue
        if line[:1] in " \t" and idx + 1 < len(lines) and _CARET.match(lines[idx + 1]):
            continue
        if "\n" in line or "\x1b" in line:
            continue
        s = line.strip()
        if not s or _SKIP_LINE.match(s) or _WHEEL_PHASE.match(s) or _INST_PHASE.match(s):
            continue
        urls: list[str] = []
        bad = False
        src = _CTRL.sub(" ", s)
        if _CRED.search(src):
            continue

        def _stash(m: re.Match[str]) -> str:
            nonlocal bad
            raw, prev = m.group(0), src[m.start() - 1 : m.start()]
            cl = ")" if prev == "(" and raw.endswith(")") else ""
            base = (raw[:-1] if cl else raw).partition("?")[0].partition("#")[0]
            if not _SAFE_URL.fullmatch(base) or (("?" in raw or "#" in raw) and (prev in "'\"" or src[m.end():].strip(" )"))):
                bad = True
            urls.append(base + cl)
            return f"\x01{len(urls) - 1}\x01"

        clean = _HTTP_URL.sub(_stash, src)
        if bad:
            continue
        q = _QPATH.sub("<path>", clean)
        if any(q[m.end():].strip(" ,;)]}") for m in _UPATH.finditer(q)):
            continue
        safe = _UPATH.sub("<path>", q)
        if _LEAK_PATH.search(safe) or ("<path>" in safe and ("'" in safe or '"' in safe)):
            continue
        for ui, u in enumerate(urls):
            safe = safe.replace(f"\x01{ui}\x01", u)
        if safe := " ".join(safe.split()):
            kept.append(safe)
    return kept


def _attach_diagnostic(result: dict[str, Any], sources: tuple[list[str], ...]) -> None:
    caller = result.get("caller_output")
    if not isinstance(caller, dict):
        return
    b = min(512, 3584 - len(json.dumps({"installer_diagnostics": result})) - 24)
    if b < 16:
        return
    kept: list[str] = []
    for lines in sources:
        if lines and (kept := _extract_safe_lines(lines)):
            break
    sel: list[str] = []
    for item in reversed(kept):
        if len(json.dumps("\n".join([item, *sel]))) <= b:
            sel.insert(0, item)
        elif not sel:
            item = item[:b]
            while item and len(json.dumps(item)) > b:
                item = item[:-max(1, (len(json.dumps(item)) - b) // 2)]
            if item:
                sel.append(item)
            break
        else:
            break
    if sel:
        caller["diagnostic"] = "\n".join(sel)


def record_caller_output(
    directory: Path, result: dict[str, Any], prefix: Mapping[str, bytes], *,
    failed: bool, lines_cls: Any, safe_fn: Callable[[Callable[[str], str], str], str],
    redactor_fn: Callable[[], Callable[[str], str]],
) -> dict[str, Any]:
    caller: dict[str, Any] = {"status": "available" if any(prefix.values()) else "empty", "phases": {}}
    captured: dict[bool, list[str]] = {False: [], True: []}
    redact: Callable[[str], str] | None = None
    for ch in ("stdout", "stderr", "stderr_tail") if failed else ("stdout", "stderr"):
        data = prefix.get(ch, b"")
        if not data:
            continue
        if len(data) > 4096 or not data.endswith(b"\n"):
            raise ValueError("caller output is not bounded complete-line evidence")
        text = data.decode("utf-8", errors="replace")
        if ch == "stdout":
            if matches := list(_WHEEL_PHASE.finditer(text)):
                caller["phases"][ch] = {"phase": matches[-1].group(1), "state": matches[-1].group(2)}
            continue
        redact = redact or redactor_fn()
        active, tail = redact, ch == "stderr_tail"
        lines: list[str] = []
        rec = lines_cls(lambda t, _r=active, _l=lines: _l.append(safe_fn(_r, t)))
        rec.feed(stderr_tail_records(text, lines_cls._PREFIX) if tail else text)
        rec.finish()
        ik = "installer_tail" if tail else "installer"
        for line in lines:
            if (m := _WHEEL_PHASE.match(line)) is not None:
                prev = caller["phases"].get(ch)
                if prev is None or prev["state"] != "failed" or m.group(2) == "failed":
                    caller["phases"][ch] = {"phase": m.group(1), "state": m.group(2)}
            elif (m := _INST_PHASE.match(line)) is not None:
                caller["phases"][ik] = {"phase": m.group(1), "state": "entered"}
        name = "caller-stderr-tail.log" if tail else "caller-stderr.log"
        write_caller_stderr(directory / name, "\n".join(lines), tail=tail)
        caller["stderr_tail_log" if tail else "stderr_log"] = name
        if failed:
            captured[tail] = lines
    result["caller_output"] = caller
    if failed:
        _attach_diagnostic(result, (captured[True], captured[False]))
    return caller
