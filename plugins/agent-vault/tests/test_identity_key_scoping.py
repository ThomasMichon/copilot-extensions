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
    """Canonicalizing kpdb at service ingress ensures symlink aliases share
    password, cache, lock, mutation invalidation, and expiry bookkeeping."""
    from agent_vault import password_lifetime, service, service_cache, service_unlock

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

    # 1. Unlock via symlink stores canonical real_db; expiry clears both password and cache
    resp = service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "master"}, str(link_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )
    assert resp["ok"] is True
    assert list(svc._password_set_at) == [str(real_db)]
    svc._password_set_at[str(real_db)] = time.time() - 120
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = SAMPLE_KEY

    password_lifetime.expire_passwords(svc)
    assert svc.cli.has_password(str(link_db)) is False
    assert svc.cli.has_password(str(real_db)) is False
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache
    assert svc._password_set_at == {}

    # 2. Re-unlock via resolved path refreshes canonical timestamp cleanly
    resp = service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "master"}, str(link_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )
    assert resp["ok"] is True
    svc._password_set_at[str(real_db)] = time.time() - 120
    resp2 = service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "master"}, str(real_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )
    assert resp2["ok"] is True
    password_lifetime.expire_passwords(svc)
    assert svc.cli.has_password(str(real_db)) is True
    assert svc.cli.has_password(str(link_db)) is True
    assert list(svc._password_set_at) == [str(real_db)]

    # 3. Entry-level mutation invalidation clears canonical cache via either alias
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = "old-secret"
    assert service_cache.clear_memory(svc, str(link_db), "Identity/PR-attribution") == 1
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache

    # 4. Locking via symlink clears resolved cache and password
    svc.cache[(str(real_db), "Identity/PR-attribution", "password")] = SAMPLE_KEY
    svc.invalidate_cache(str(link_db))
    assert (str(real_db), "Identity/PR-attribution", "password") not in svc.cache
    svc.cli.clear_password(str(link_db))
    assert svc.cli.has_password(str(real_db)) is False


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
def test_symlink_removal_retargeting_and_expiry_short_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover unlock-real/cache-symlink removal, retarget->unlock-B preserving A's
    expiry tracking, and deadline short-circuit before has_password()."""
    from agent_vault import password_lifetime, service, service_unlock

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

    svc = service.VaultService()
    svc.password_ttl = 60
    monkeypatch.setattr(svc.cli, "verify_password", lambda kpdb, pw: True)
    monkeypatch.setattr(svc.cli, "get_entry", lambda kpdb, entry, field: SAMPLE_KEY)
    monkeypatch.setenv("AGENT_VAULT_CACHE", "0")

    # 1. Unlock A directly, read/cache through symlink L->A, then remove L before locking A
    assert service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "pw-a"}, str(db_a), "", "", "test",
        password_ttl=60, logger=service.log,
    )["ok"] is True
    got = svc.handle_request({"action": "get", "entry": "Identity/PR-attribution", "field": "password", "kpdb": str(link_db)})
    assert got["ok"] is True and got["value"] == SAMPLE_KEY
    # Cached under canonical db_a, so removing L cannot strand the cache entry
    assert (str(db_a), "Identity/PR-attribution", "password") in svc.cache
    link_dir.unlink()
    svc.invalidate_cache(str(db_a))
    svc.cli.clear_password(str(db_a))
    assert (str(db_a), "Identity/PR-attribution", "password") not in svc.cache

    # 2. Unlock L->A and cache A, retarget L->B, unlock L (now B):
    #    A's expiry tracking must stay intact and clear A while B stays unlocked!
    link_dir.symlink_to(dir_a)
    assert service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "pw-a"}, str(link_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )["ok"] is True
    assert svc.handle_request({"action": "get", "entry": "Identity/PR-attribution", "field": "password", "kpdb": str(link_db)})["ok"] is True
    svc._password_set_at[str(db_a)] = time.time() - 120

    link_dir.unlink()
    link_dir.symlink_to(dir_b)
    assert service_unlock.handle_unlock(
        svc, {"action": "unlock", "password": "pw-b"}, str(link_db), "", "", "test",
        password_ttl=60, logger=service.log,
    )["ok"] is True
    # Both A (expired) and B (fresh) are tracked independently by canonical path
    assert str(db_a) in svc._password_set_at and str(db_b) in svc._password_set_at
    password_lifetime.expire_passwords(svc)
    assert (str(db_a), "Identity/PR-attribution", "password") not in svc.cache
    assert svc.cli.has_password(str(db_a)) is False
    assert svc.cli.has_password(str(db_b)) is True
    assert str(db_a) not in svc._password_set_at and str(db_b) in svc._password_set_at

    # 3. Fresh password deadline short-circuits BEFORE calling has_password()
    monkeypatch.setattr(svc.cli, "has_password", lambda k: (_ for _ in ()).throw(AssertionError("must short-circuit")))
    password_lifetime.expire_passwords(svc)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_cutover_handoff_from_legacy_symlink_canonicalizes_password_and_deadline(
    tmp_path: Path,
) -> None:
    """Adopting a symlink-keyed auth state from an older daemon canonicalizes
    password and inherited lifetime keys together so expiry still fires after
    symlink removal."""
    from agent_vault import cutover, password_lifetime, service

    dir_a = tmp_path / "a"
    dir_a.mkdir()
    db_a = dir_a / "shared.kdbx"
    db_a.write_bytes(b"a")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(dir_a)
    link_db = link_dir / "shared.kdbx"

    svc = service.VaultService()
    svc.password_ttl = 3600
    now = time.time()
    payload = {
        "contract": cutover.AUTH_STATE_CONTRACT,
        "version": 1,
        "passwords": {
            str(link_db): {
                "password": "inherited-master",
                "set_at": now - 10.0,
                "expires_at": now + 30.0,
            },
        },
    }
    assert cutover.apply_auth_state(svc, payload) == 1
    assert str(db_a) in svc._password_set_at
    assert svc._password_handoff_deadlines.get(str(db_a)) == now + 30.0
    assert svc.cli.has_password(str(db_a)) is True

    # Remove symlink and expire the inherited deadline -> db_a must clear cleanly
    link_dir.unlink()
    svc._password_handoff_deadlines[str(db_a)] = now - 1.0
    password_lifetime.expire_passwords(svc)
    assert svc.cli.has_password(str(db_a)) is False
    assert svc._password_set_at == {}
    assert svc._password_handoff_deadlines == {}
