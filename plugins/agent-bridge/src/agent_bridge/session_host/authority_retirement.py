"""The legacy far-side abort's descriptor-bound authority capture journal."""

import shlex

DIRECTORY_SOURCE = """
def open_authority_directory(path):
    parent, leaf = os.path.split(path)
    parts = parent.split("/")[1:]
    if (
        not path.startswith("/") or leaf in ("", ".", "..")
        or parent != "/" and any(part in ("", ".", "..") for part in parts)
    ):
        raise OSError("invalid authority path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in parts if parent != "/" else ():
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        identity = os.fstat(fd)
        if identity.st_uid != os.geteuid() or identity.st_mode & 0o022:
            raise OSError("unsafe authority directory")
        result = fd, leaf, (identity.st_dev, identity.st_ino)
        fd = None
        return result
    finally:
        if fd is not None:
            os.close(fd)


def lock_authority_directory(fd):
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def authority_prefix(leaf):
    import hashlib
    return ".retire-" + hashlib.sha256(leaf.encode()).hexdigest() + "-"


def verify_authority_directory(path, expected):
    other, _, identity = open_authority_directory(path)
    os.close(other)
    if identity != expected:
        raise OSError("authority directory changed")
"""

RETIREMENT_SOURCE = DIRECTORY_SOURCE + """

def stamp(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns


def load_at(fd, name):
    import stat
    try:
        raw_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None, "authority absent", None
    except OSError:
        return None, "authority unreadable", None
    with os.fdopen(raw_fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_mode & 0o022:
            return None, "authority unreadable", None
        raw = handle.read(65537)
        after = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stamp(before) != stamp(after):
            return None, "authority unreadable", None
    if len(raw) > 65536:
        return None, "authority malformed", stamp(before)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return None, "authority malformed", stamp(before)
    return data, "", stamp(before)


class AuthorityRetirement:
    def __init__(self):
        self.fd, self.leaf, self.identity = open_authority_directory(path)
        self.receipt_fd = None
        tag = hashlib.sha256((self.leaf + "\\\\0" + session_id + "\\\\0" + nonce_sha).encode()).hexdigest()
        self.journal = authority_prefix(self.leaf) + tag + ".json"
        self.completed = self.journal.removesuffix(".json") + ".done"
        self.partial = self.journal.removesuffix(".json") + ".part"
        self.receipt_name = self.journal
        self.intent = None

    def verify_directory(self):
        verify_authority_directory(path, self.identity)

    def read(self, name):
        self.verify_directory()
        return load_at(self.fd, name)

    def _open_receipt(self, flags, name):
        import fcntl
        import stat
        self.verify_directory()
        fd = os.open(
            name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1
            ):
                raise OSError("unsafe retirement receipt")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.receipt_fd = fd
            self.receipt_name = name
        except BaseException:
            os.close(fd)
            raise

    def _same_receipt(self):
        info = os.stat(self.receipt_name, dir_fd=self.fd, follow_symlinks=False)
        if stamp(info) != stamp(os.fstat(self.receipt_fd)):
            raise OSError("retirement receipt changed")

    def resume(self):
        try:
            self._open_receipt(os.O_RDWR, self.journal)
        except FileNotFoundError:
            try:
                self._open_receipt(os.O_RDWR, self.completed)
            except FileNotFoundError:
                return None
        self._same_receipt()
        raw = os.read(self.receipt_fd, 4097)
        try:
            data = json.loads(raw) if len(raw) <= 4096 else None
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("process"), dict):
            raise OSError("retirement receipt unreadable")
        capture = data.get("capture")
        if (
            data.get("version") != 1 or data.get("directory") != list(self.identity)
            or data.get("name") != self.leaf or data.get("session") != session_id
            or data.get("nonce_digest") != nonce_sha or not isinstance(capture, str)
            or len(capture) != 41 or not capture.startswith(".capture-")
            or any(ch not in "0123456789abcdef" for ch in capture[9:])
            or authority_identity(data["process"]) != data["process"]
        ):
            raise OSError("retirement receipt disagrees with this attempt")
        self.verify_directory()
        self._same_receipt()
        os.fsync(self.receipt_fd)
        os.fsync(self.fd)
        self.intent = data
        return data["process"]

    def publish(self, identity):
        import stat

        self.intent = {
            "version": 1, "directory": list(self.identity), "name": self.leaf,
            "session": session_id, "nonce_digest": nonce_sha,
            "capture": ".capture-" + os.urandom(16).hex(), "process": identity,
        }
        self.verify_directory()
        try:
            stale = os.stat(self.partial, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if (
                not stat.S_ISREG(stale.st_mode) or stale.st_uid != os.geteuid()
                or stale.st_mode & 0o077 or stale.st_nlink != 1
            ):
                raise OSError("unrecognized retirement staging receipt")
            self.remove(self.partial, stamp(stale))
        self._open_receipt(os.O_WRONLY | os.O_CREAT | os.O_EXCL, self.partial)
        raw = json.dumps(self.intent, separators=(",", ":")).encode()
        if len(raw) > 4096 or os.write(self.receipt_fd, raw) != len(raw):
            raise OSError("retirement receipt incomplete")
        os.fsync(self.receipt_fd)
        self.verify_directory()
        self._same_receipt()
        if self.read(self.journal)[1] != "authority absent":
            raise OSError("retirement journal appeared during staging")
        os.rename(self.partial, self.journal, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        self.receipt_name = self.journal
        os.fsync(self.fd)

    def remove(self, name, observed):
        self.verify_directory()
        actual = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        if stamp(actual) != observed:
            raise OSError("authority entry changed")
        os.unlink(name, dir_fd=self.fd)
        os.fsync(self.fd)

    def complete(self, outcome):
        self.verify_directory()
        if self.intent is not None:
            if self.read(self.intent["capture"])[1] != "authority absent":
                raise OSError("capture cleanup not confirmed")
            self._same_receipt()
            if self.receipt_name == self.journal:
                if self.read(self.completed)[1] != "authority absent":
                    raise OSError("retirement completion conflicts with its journal")
                os.rename(self.journal, self.completed, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                os.fsync(self.fd)
        return outcome

    def retire(self, identity):
        def ours(record):
            return record is not None and names_launch(record) and authority_identity(record) == identity

        def successor(record):
            return (
                record is not None and launch_digest(record) is not None
                and authority_identity(record) is not None and not names_launch(record)
            )

        lock_authority_directory(self.fd)
        self.verify_directory()
        if self.intent is None:
            observed = self.resume()
            if observed is not None and observed != identity:
                return "failed"
        capture = self.intent["capture"] if self.intent is not None else None
        if capture is not None:
            captured, problem, saved = self.read(capture)
        else:
            captured, problem, saved = None, "authority absent", None
        current, current_problem, _ = self.read(self.leaf)
        if problem == "authority absent":
            if successor(current):
                return self.complete("superseded")
            if current_problem == "authority absent":
                return self.complete("absent")
            if not ours(current):
                return "failed"
            if self.intent is None:
                self.publish(identity)
                capture = self.intent["capture"]
            self.verify_directory()
            self._same_receipt()
            if self.read(capture)[1] != "authority absent":
                return "failed"
            os.rename(self.leaf, capture, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
            captured, problem, saved = self.read(capture)
        if saved is None:
            return "failed"
        owned = ours(captured)
        if not owned:
            # Restore a raced-in record only into a vacant name. If a
            # different successor now occupies it, preserve both records.
            self.verify_directory()
            if self.read(capture)[2] != saved:
                return "failed"
            try:
                os.link(capture, self.leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            except FileExistsError:
                pass
            else:
                os.fsync(self.fd)
            current, _, linked = self.read(self.leaf)
            _, _, saved = self.read(capture)
            if linked is None or saved is None or linked[:2] != saved[:2]:
                return "failed"
            if not successor(current):
                return "failed"
        self.remove(capture, saved)
        current, problem, _ = self.read(self.leaf)
        if successor(current):
            return self.complete("superseded")
        if owned and problem == "authority absent":
            return self.complete("retired")
        return "failed"
"""


def clear_authority_command(path: str) -> str:
    """The legacy launch's existing reset, under the same directory exclusion."""
    source = "import os, stat, sys\n" + DIRECTORY_SOURCE + """
try:
    path = sys.argv[1]
    fd, leaf, identity = open_authority_directory(path)
    lock_authority_directory(fd)
    verify_authority_directory(path, identity)
    prefix = authority_prefix(leaf)
    receipts = [name for name in os.listdir(fd) if name.startswith(prefix)]
    if any(name.endswith(".json") for name in receipts):
        raise OSError("legacy authority retirement is not settled")
    verify_authority_directory(path, identity)
    try:
        os.unlink(leaf, dir_fd=fd)
    except FileNotFoundError:
        pass
    for name in receipts:
        suffix = name[len(prefix):]
        if (
            len(suffix) != 69 or not suffix.endswith((".done", ".part"))
            or any(ch not in "0123456789abcdef" for ch in suffix[:64])
        ):
            continue
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (
            stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid()
            and entry.st_nlink == 1 and not entry.st_mode & 0o077
        ):
            verify_authority_directory(path, identity)
            os.unlink(name, dir_fd=fd)
    if receipts:
        os.fsync(fd)
    verify_authority_directory(path, identity)
except OSError:
    raise SystemExit(1)
"""
    return f"python3 -I -S -c {shlex.quote(source)} {shlex.quote(path)}"
