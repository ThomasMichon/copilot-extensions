"""Tests for scoped identity-key listing and symlink-aware kpdb password lookup."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import subprocess
import time

import pytest

from agent_vault import identity_key, keepassxc

SAMPLE_KEY = base64.b64encode(bytes(range(32))).decode("ascii")


def test_read_identity_key_ignores_unrelated_duplicates_and_malformed_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real personal KeePass databases often contain Recycle Bin duplicates or
    unrelated entries with slashes/spaces in their titles; read_identity_key
    must validate only the target entry's own lineage."""
    backend = keepassxc.KeePassXCBackend()
    backend._cli_path = "fixture-cli"
    backend.set_password("/vault/shared.kdbx", "master")

    listing = "\n".join([
        "Identity/",
        "Identity/PR-attribution",
        "Identity/Other / Entry With Slash",
        "Recycle Bin/",
        "Recycle Bin/Duplicate",
        "Recycle Bin/Duplicate",
        "Personal/",
        "Personal/ Trailing Space ",
        "Banking/Chase / Checking",
    ]) + "\n"

    def fake_identity_run(
        kpdb: str, args: list[str], deadline: float,
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "ls":
            return subprocess.CompletedProcess(args, 0, listing, "")
        if args[0] == "show":
            return subprocess.CompletedProcess(args, 0, SAMPLE_KEY + "\n", "")
        raise AssertionError(f"unexpected args: {args}")

    monkeypatch.setattr(backend, "_identity_run", fake_identity_run)
    assert backend.read_identity_key("/vault/shared.kdbx", "Identity/PR-attribution", time.monotonic() + 10) == SAMPLE_KEY


@pytest.mark.parametrize(
    "bad_listing",
    [
        "Identity/\nIdentity/PR-attribution\nIdentity/PR-attribution\n",
        "Identity/\nIdentity/PR-attribution/\n",
        "Identity/\nIdentity/PR-attribution \n",
        "Identity/\nIdentity/ PR-attribution\n",
        "Identity/PR-attribution\n",
        "Identity/\nIdentity/PR-attribution/nested\n",
    ],
)
def test_read_identity_key_still_rejects_ambiguous_or_malformed_target_lineage(
    monkeypatch: pytest.MonkeyPatch,
    bad_listing: str,
) -> None:
    backend = keepassxc.KeePassXCBackend()
    backend._cli_path = "fixture-cli"
    backend.set_password("/vault/shared.kdbx", "master")
    monkeypatch.setattr(
        backend, "_identity_run",
        lambda kpdb, args, deadline: subprocess.CompletedProcess(args, 0, bad_listing, ""),
    )
    with pytest.raises(identity_key.IdentityKeyError) as exc_info:
        backend.read_identity_key("/vault/shared.kdbx", "Identity/PR-attribution", time.monotonic() + 10)
    assert exc_info.value.code == "ambiguous_entry"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_keepassxc_backend_matches_symlinked_kpdb_unlock_state(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_db = real_dir / "shared.kdbx"
    real_db.write_bytes(b"kdbx")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    link_db = link_dir / "shared.kdbx"

    backend = keepassxc.KeePassXCBackend()
    backend.set_password(str(link_db), "secret-master")

    assert backend.has_password(str(link_db)) is True
    assert backend.has_password(str(real_db)) is True
    assert backend.get_password(str(real_db)) == "secret-master"

    # Clearing via the resolved path also clears the symlinked entry
    backend.clear_password(str(real_db))
    assert backend.has_password(str(link_db)) is False
    assert backend.has_password(str(real_db)) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_service_alias_lock_expiry_and_reunlock_stay_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlocking through a symlink and locking/expiring/re-unlocking through its
    resolved path must invalidate memory cache and lifetime entries consistently."""
    from agent_vault import password_lifetime, service, service_unlock

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_db = real_dir / "shared.kdbx"
    real_db.write_bytes(b"kdbx")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    link_db = link_dir / "shared.kdbx"

    svc = service.VaultService()
    svc.password_ttl = 60
    monkeypatch.setattr(svc.cli, "verify_password", lambda kpdb, pw: pw == "master")

    # 1. Unlock via symlink, populate memory cache under resolved path, expire TTL
    svc.cli.set_password(str(link_db), "master")
    svc._password_set_at[str(link_db)] = time.time() - 120
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = SAMPLE_KEY

    password_lifetime.expire_passwords(svc)
    assert svc.cli.has_password(str(link_db)) is False
    assert svc.cli.has_password(str(real_db)) is False
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache
    assert svc._password_set_at == {}

    # 2. Unlock via symlink (old timestamp), then re-unlock via resolved path ->
    #    old symlink timestamp must NOT linger and prematurely expire the new unlock!
    svc.cli.set_password(str(link_db), "master")
    svc._password_set_at[str(link_db)] = time.time() - 120
    resp = service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "master"}, str(real_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )
    assert resp["ok"] is True
    password_lifetime.expire_passwords(svc)
    assert svc.cli.has_password(str(real_db)) is True
    assert svc.cli.has_password(str(link_db)) is True
    assert list(svc._password_set_at) == [str(real_db)]

    # 3. Locking via symlink clears resolved cache and password
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = SAMPLE_KEY
    svc.invalidate_cache(str(link_db))
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache
    svc.cli.clear_password(str(link_db))
    assert svc.cli.has_password(str(real_db)) is False

    # 4. Entry-level mutation invalidation (rotation/removal) clears symlink cache aliases
    from agent_vault import service_cache

    svc.cache[(str(link_db), "Identity/PR-attribution", "password")] = "old-secret"
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = "old-secret"
    removed = service_cache.clear_memory(svc, str(real_db), "Identity/PR-attribution")
    assert removed == 2
    assert (str(link_db), "Identity/PR-attribution", "password") not in svc.cache
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache


def test_whitespace_padded_target_segment_is_rejected_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = keepassxc.KeePassXCBackend()
    backend._cli_path = "fixture-cli"
    backend.set_password("/vault/shared.kdbx", "master")
    monkeypatch.setattr(
        backend, "_identity_run",
        lambda kpdb, args, deadline: subprocess.CompletedProcess(args, 0, "Identity/\nIdentity/ key\n", ""),
    )
    with pytest.raises(identity_key.IdentityKeyError) as exc_info:
        backend.read_identity_key("/vault/shared.kdbx", "Identity/ key", time.monotonic() + 10)
    assert exc_info.value.code == "ambiguous_entry"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_symlink_removal_and_retargeting_still_invalidate_cache_on_expiry(
    tmp_path: Path,
) -> None:
    """Retained unlock-time database identity ensures expiry invalidates the
    original resolved-path cache even if the unlock symlink is deleted or
    retargeted to another database before expiry."""
    from agent_vault import password_lifetime, service

    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    db_a = dir_a / "shared.kdbx"
    db_b = dir_b / "shared.kdbx"
    db_a.write_bytes(b"a")
    db_b.write_bytes(b"b")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(dir_a)
    link_db = link_dir / "shared.kdbx"

    # Case 1: Unlock via symlink, cache via resolved db_a, then REMOVE symlink before expiry
    svc = service.VaultService()
    svc.password_ttl = 60
    svc.cli.set_password(str(link_db), "master-a")
    svc._password_set_at[str(link_db)] = time.time() - 120
    svc.cache[(str(db_a), "Identity/PR-attribution", "password")] = SAMPLE_KEY

    link_dir.unlink()
    password_lifetime.expire_passwords(svc)
    assert (str(db_a), "Identity/PR-attribution", "password") not in svc.cache
    assert svc.cli.has_password(str(db_a)) is False
    assert svc._password_set_at == {}

    # Case 2: Unlock via symlink -> dir_a, cache via db_a, then RETARGET symlink -> dir_b
    link_dir.symlink_to(dir_a)
    svc.cli.set_password(str(link_db), "master-a")
    svc._password_set_at[str(link_db)] = time.time() - 120
    svc.cache[(str(db_a), "Identity/PR-attribution", "password")] = SAMPLE_KEY

    link_dir.unlink()
    link_dir.symlink_to(dir_b)
    # Retargeted symlink must NOT grant access to db_b's unlock state
    assert svc.cli.has_password(str(db_b)) is False
    # Expiry must still clear db_a's cached credential and unlocked password
    password_lifetime.expire_passwords(svc)
    assert (str(db_a), "Identity/PR-attribution", "password") not in svc.cache
    assert svc.cli.has_password(str(db_a)) is False
    assert svc._password_set_at == {}
