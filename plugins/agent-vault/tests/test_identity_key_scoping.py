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
