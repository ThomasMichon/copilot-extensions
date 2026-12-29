"""Encrypted identity marker for PR source attribution (effort
``pr-attribution-codenames``, encrypted-identity-marker slice, Piece 2).

A THIRD, independent layer alongside the existing ``codename=``/``root=``
marker fields (see :mod:`agent_worktrees.providers.attribution` and
:mod:`agent_worktrees.root_chain`) -- never a replacement for either. Where
``codename=`` only decodes via local tracking-store access or an automated
cross-machine SSH scan, this field is a small AES-256-GCM-encrypted blob
carrying the **full raw identity** (worktree id, machine, session, head SHA,
project, timestamp -- the raw marker's identity fields plus additional
project and UTC timestamp metadata) that only the holder of a shared key can decrypt --
anyone else sees only opaque ciphertext, so it is exactly as public-safe as
``codename=`` itself. This module is mode-agnostic (it builds/decrypts a
payload regardless of why it was called); ``codename`` is the one caller
that actually wires it into a published marker (see
:func:`agent_worktrees.root_chain.build_codename_marker_with_root`) --
``true`` mode already discloses the underlying worktree identity in plaintext, and
``false`` (anonymous opt-out) never publishes any marker, encrypted or not.

Key custody uses one base64-encoded 32-byte owner key shared across machines.
A configured agent-vault payload retrieves that common synced entry through
its protected local cache only: no implicit unlock or key creation. DPAPI/KEK
protection wraps only the local cached copy, not the portable identity key.
An explicit file override remains compatible with that same shared key;
without a configured vault source, legacy OneDrive file resolution remains.
Configured vault failures never silently select another source.

The key is never auto-generated on publication: :func:`load_identity_key`
reads an already-provisioned file or protected vault cache and returns ``None``
when unavailable. :func:`generate_identity_key` is explicit file provisioning
for legacy adopters and refuses generation when a vault source is configured.

Kept as its own module (mirroring :mod:`agent_worktrees.root_chain`'s own
rationale) rather than growing ``pr_ops.py``/``tracking.py``/``config.py``,
all three already at their ``tools/check-module-size.py`` shrink-only
ceiling.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import json
import logging
import os
import secrets
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import tracking
    from .origin_identity import OriginIdentity

#: Raw symmetric key size (AES-256).
KEY_BYTES = 32
#: GCM standard nonce size.
NONCE_BYTES = 12
#: Sealed-blob magic + version, distinguishing this format from any other
#: base64 payload that might accidentally be fed to :func:`decrypt_identity_payload`.
MARKER_MAGIC = b"AWI1"
#: Explicit override: an absolute path to the key file. Takes precedence over
#: the OneDrive-rooted default below.
KEY_ENV_VAR = "AGENT_WORKTREES_IDENTITY_KEY"
KEY_FILENAME = "identity.key"
#: Subfolder under the resolved OneDrive root -- mirrors
#: ``agent_logger.sync.targets.filesystem.OneDriveTarget``'s own
#: ``Apps/<plugin>/...`` convention for a shared, fleet-wide app folder.
DEFAULT_KEY_SUBDIR = "Apps/agent-worktrees"
#: Current payload schema version.
PAYLOAD_VERSION = 1
log = logging.getLogger("agent-worktrees")


class IdentityMarkerError(RuntimeError):
    """Raised for identity-marker key/encrypt/decrypt failures.

    Never raised by the PR-publish hot path
    (:func:`encrypt_identity_payload`/:func:`identity_marker_field`), which
    degrades to ``None`` instead -- a missing key or missing ``cryptography``
    dependency must omit this optional layer, never block a PR publish.
    Raised by the operator-invoked reverse-lookup path
    (:func:`decrypt_identity_payload`, :func:`generate_identity_key`).
    """


def resolve_onedrive_root() -> Path | None:
    """Resolve the OneDrive root for the current OS, or ``None``.

    Honors the Windows ``OneDrive*`` environment variables first, then falls
    back to ``~/OneDrive`` if it exists. Duplicated from
    ``agent_logger.sync.targets.filesystem.resolve_onedrive_root`` (same
    logic, independently owned) -- this plugin does not depend on
    agent-logger.
    """
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(var)
        if value and Path(value).is_dir():
            return Path(value)
    fallback = Path.home() / "OneDrive"
    if fallback.is_dir():
        return fallback
    return None


def default_identity_key_path() -> Path | None:
    """Default location for the shared identity key: a OneDrive-synced
    folder, so the SAME key file is available to decrypt markers on ANY of
    the operator's machines. Returns ``None`` when no OneDrive root resolves
    on this machine (the layer then stays inert unless
    :data:`KEY_ENV_VAR` names an explicit path).
    """
    root = resolve_onedrive_root()
    if root is None:
        return None
    return root / DEFAULT_KEY_SUBDIR / KEY_FILENAME


def identity_key_path() -> Path | None:
    """Resolve the identity-key file path: :data:`KEY_ENV_VAR` (explicit
    override) first, else the OneDrive-rooted default. Returns ``None`` when
    neither resolves.
    """
    override = os.environ.get(KEY_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return default_identity_key_path()


def is_encrypted_identity_required() -> bool:
    """True when strict encrypted PR attribution enforcement is configured."""
    from . import identity_github, identity_vault_settings

    return (
        identity_github.require_encrypted_configured()
        or identity_vault_settings.require_encrypted_configured()
    )


def preflight_codename_encryption(
    record: tracking.WorktreeRecord | None,
    *,
    effective_attribution: object,
    source_attribution_configured: bool,
    allow_missing_codename: bool = False,
) -> str | None:
    """Preflight strict encrypted attribution before any push/create side effects.

    Returns an error string when strict encryption is enabled and codename-mode
    publication cannot produce ``enc=``, or ``None`` when publication may proceed.
    Explicit anonymous opt-out (``effective_attribution is False``) and raw
    internal attribution (``True``) are unaffected.
    """
    if effective_attribution != "codename" or not is_encrypted_identity_required():
        return None
    if record is None:
        return (
            "Encrypted PR attribution is required, but no managed worktree record "
            "is available."
        )
    from . import codename as codename_mod
    from .providers import attribution as attr

    if record.codename or not allow_missing_codename:
        if not isinstance(record.codename, str) or not codename_mod.is_valid_handle(record.codename):
            return (
                "Encrypted PR attribution is required, but this worktree has no valid "
                "publishable codename."
            )
        if not attr.may_publish_codename(
            codename_source=record.codename_source,
            source_attribution_configured=source_attribution_configured,
        ):
            return (
                "Encrypted PR attribution is required, but this worktree's codename "
                "provenance is not authorized for publication."
            )
    key, diagnostic = _resolve_active_identity_key_with_diagnostic()
    if key is None:
        if diagnostic:
            return f"Encrypted PR attribution is required: {diagnostic}"
        return (
            "Encrypted PR attribution is required, but no shared identity key is available. "
            "Run `agent-worktrees identity-github refresh` (or `identity-vault setup`)."
        )
    try:
        _aesgcm(key).encrypt(b"\x00" * NONCE_BYTES, b"{}", None)
    except Exception:
        return (
            "Encrypted PR attribution is required, but the encryption backend is unavailable."
        )
    return None


def preflight_pr_encryption(
    record: tracking.WorktreeRecord | None,
    target_pr: tracking.PRRecord | None,
    *,
    live_attribution: object,
    source_attribution_configured: bool,
    allow_missing_codename: bool = False,
) -> str | None:
    """Preflight strict encrypted attribution using frozen PR policy when present."""
    if target_pr is not None and target_pr.attribution_mode:
        mode_map: dict[str, object] = {"codename": "codename", "true": True, "false": False}
        effective = mode_map.get(target_pr.attribution_mode, False)
        explicit = target_pr.attribution_explicit
    else:
        effective = live_attribution
        explicit = source_attribution_configured
    return preflight_codename_encryption(
        record,
        effective_attribution=effective,
        source_attribution_configured=explicit,
        allow_missing_codename=allow_missing_codename,
    )


_UNSET_TARGET = object()


def preflight_create_encryption(
    record: tracking.WorktreeRecord | None,
    *,
    new: bool,
    branch: str | None,
    live_attribution: object,
    source_attribution_configured: bool,
    target_pr: tracking.PRRecord | None | object = _UNSET_TARGET,
) -> str | None:
    """Resolve any live reused PR target and preflight its effective encryption policy."""
    from . import tracking as _tracking

    existing: tracking.PRRecord | None = None
    if target_pr is not _UNSET_TARGET:
        if isinstance(target_pr, _tracking.PRRecord) and not _tracking._pr_is_terminal(target_pr):
            existing = target_pr
    elif not new and record is not None:
        if branch:
            existing = next(
                (p for p in record.prs if p.branch == branch and not _tracking._pr_is_terminal(p)),
                None,
            )
            if (
                existing is None
                and record.pr is not None
                and record.pr.branch == branch
                and not _tracking._pr_is_terminal(record.pr)
            ):
                existing = record.pr
        else:
            cand = record.active_pr() or record.pr
            if cand is not None and not _tracking._pr_is_terminal(cand):
                existing = cand
    # Only fresh/unopened PRs run initial-open codename backfill; already-numbered
    # PRs update via refresh_source_attribution() and require a codename upfront.
    allow_missing_codename = existing is None or existing.number is None
    return preflight_pr_encryption(
        record, existing,
        live_attribution=live_attribution,
        source_attribution_configured=source_attribution_configured,
        allow_missing_codename=allow_missing_codename,
    )


def preflight_push_attribution(
    worktree_id: str,
    feature: str,
    config: Any,
    record: tracking.WorktreeRecord,
    pushed_pr: tracking.PRRecord | None,
) -> str | None:
    """Validate branch leak policy and strict encrypted attribution before pushing."""
    from .providers.attribution import BranchLeakError, validate_effective_head

    prcfg = config.default_repo.pr
    try:
        validate_effective_head(
            feature, worktree_id=worktree_id,
            machine=(config.machine, record.machine, record.execution_machine),
            source_attribution=prcfg.source_attribution,
            record=record, source_attribution_configured=prcfg.source_attribution_configured,
        )
    except BranchLeakError as exc:
        return str(exc)
    return preflight_pr_encryption(
        record, pushed_pr,
        live_attribution=prcfg.source_attribution,
        source_attribution_configured=prcfg.source_attribution_configured,
    )


_SCOPED_KEY_CACHE: contextvars.ContextVar[list[tuple[tuple[bytes, ...], str | None]] | None] = (
    contextvars.ContextVar("agent_worktrees_scoped_identity_key_cache", default=None)
)


@contextlib.contextmanager
def scoped_identity_key_cache() -> Iterator[None]:
    """Reuse one identity-key lookup across preflight and encryption within one write."""
    if _SCOPED_KEY_CACHE.get() is not None:
        yield
        return
    token = _SCOPED_KEY_CACHE.set([])
    try:
        yield
    finally:
        _SCOPED_KEY_CACHE.reset(token)


def load_identity_keys_with_diagnostic() -> tuple[tuple[bytes, ...], str | None]:
    """Load usable owner keys and return ``(keys, sanitized_diagnostic_or_none)``."""
    slot = _SCOPED_KEY_CACHE.get()
    if slot is not None and slot:
        return slot[0]

    from . import identity_github
    from .identity_vault import legacy_argv_override, load_cached_vault_keys_result
    from .identity_vault_settings import configured as vault_configured

    result: tuple[tuple[bytes, ...], str | None]
    explicit = os.environ.get(KEY_ENV_VAR)
    if not explicit:
        if identity_github.configured():
            cached = identity_github.load_cached_github_keyring()
            if cached is not None:
                result = (identity_github.ordered_keys(*cached), None)
            else:
                result = (
                    (),
                    "Configured GitHub identity cache is empty or unreadable. "
                    "Run `agent-worktrees identity-github refresh` to populate the local cache.",
                )
            if slot is not None:
                slot.append(result)
            return result
        if legacy_argv_override() is not None or vault_configured():
            vault_res = load_cached_vault_keys_result()
            if vault_res.reason is not None:
                log.warning(
                    "Encrypted PR attribution omitted: shared vault key unavailable (%s); %s",
                    vault_res.reason,
                    vault_res.message or "explicitly populate its protected cache after unlocking.",
                )
            result = (vault_res.keys, vault_res.message)
            if slot is not None:
                slot.append(result)
            return result
    path = identity_key_path()
    if path is None:
        result = ((), None)
    else:
        try:
            with path.open("rb") as stream:
                raw_bytes = stream.read(identity_github.MAX_REMOTE_BYTES + 1)
            if len(raw_bytes) > identity_github.MAX_REMOTE_BYTES:
                raise ValueError("oversized key")
            active_kid, keys = identity_github.parse_keyring_bytes(raw_bytes)
            result = (identity_github.ordered_keys(active_kid, keys), None)
        except FileNotFoundError:
            result = ((), None)
        except (OSError, ValueError, binascii.Error, UnicodeError):
            log.warning("Encrypted PR attribution omitted: identity key is unreadable or invalid.")
            result = ((), "Configured identity key file is unreadable or invalid.")
    if slot is not None:
        slot.append(result)
    return result


def load_identity_keys() -> tuple[bytes, ...]:
    """Load all usable shared owner keys (active key first, then prior keys).

    Precedence:
    1. Explicit ``AGENT_WORKTREES_IDENTITY_KEY`` file override (raw key or keyring JSON).
    2. Configured private GitHub repo cache (``identity-github.json``); fails closed
       rather than falling back to an unrelated source.
    3. Configured vault cache (``identity-vault.json`` / ``AGENT_WORKTREES_IDENTITY_VAULT_ARGV``);
       fails closed rather than falling back to an unrelated source.
    4. Legacy OneDrive shared file discovery.
    """
    return load_identity_keys_with_diagnostic()[0]


def load_identity_key_with_diagnostic() -> tuple[bytes | None, str | None]:
    """Load the active shared owner key alongside any sanitized failure diagnostic."""
    keys, diagnostic = load_identity_keys_with_diagnostic()
    return (keys[0] if keys else None), diagnostic


def load_identity_key() -> bytes | None:
    """Load the active shared owner key from the configured carrier or file."""
    keys = load_identity_keys()
    return keys[0] if keys else None


_DEFAULT_LOAD_IDENTITY_KEYS = load_identity_keys
_DEFAULT_LOAD_IDENTITY_KEY = load_identity_key


def _resolve_active_identity_key_with_diagnostic() -> tuple[bytes | None, str | None]:
    if load_identity_key is not _DEFAULT_LOAD_IDENTITY_KEY:
        return load_identity_key(), None
    if load_identity_keys is not _DEFAULT_LOAD_IDENTITY_KEYS:
        keys = load_identity_keys()
        return (keys[0] if keys else None), None
    return load_identity_key_with_diagnostic()


def generate_identity_key(path: Path | None = None, *, force: bool = False) -> Path:
    """Create a new base64-encoded random 32-byte identity key file at
    *path* (default: :func:`identity_key_path`'s resolution).

    Explicit, operator-invoked only (a CLI verb or this module's own
    ``generate`` entry point below) -- never called automatically from a PR-
    publish path. Refuses to overwrite an existing key unless *force* is set,
    since overwriting silently would strand every marker already published
    under the old key (they would stop decrypting, with no warning).
    """
    from . import identity_github
    from .identity_vault import legacy_argv_override
    from .identity_vault_settings import configured

    if identity_github.configured():
        raise IdentityMarkerError(
            "GitHub-backed identity uses one shared private-repo keyring; "
            "provision it with `agent-worktrees identity-github setup`, not a machine file"
        )
    if legacy_argv_override() is not None or configured():
        raise IdentityMarkerError(
            "vault-backed identity uses one shared owner key; provision it in the vault, "
            "not as a new machine file"
        )
    target = path or identity_key_path()
    if target is None:
        raise IdentityMarkerError(
            "no identity key path resolvable -- set "
            f"{KEY_ENV_VAR} or ensure a OneDrive root is available"
        )
    if target.exists() and not force:
        raise IdentityMarkerError(
            f"identity key already exists at {target} (use --force to overwrite)"
        )
    tmp: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".identity-", dir=target.parent)
        tmp = Path(name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(base64.b64encode(secrets.token_bytes(KEY_BYTES)))
        if force:
            os.replace(tmp, target)
        else:
            # Publish a complete file without replacing a concurrent creator's key.
            os.link(tmp, target)
    except FileExistsError as exc:
        raise IdentityMarkerError("identity key already exists; it was not overwritten") from exc
    except OSError as exc:
        raise IdentityMarkerError("could not create identity key file") from exc
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return target


def _aesgcm(key: bytes) -> Any:
    if os.name == "nt":
        from .identity_crypto_windows import WindowsAESGCM

        return WindowsAESGCM(key)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore[import-not-found]
    except ImportError as exc:
        raise IdentityMarkerError(
            "the 'cryptography' package is required for the encrypted "
            "identity marker but is not importable on this runtime"
        ) from exc
    return AESGCM(key)


def build_identity_payload(
    *,
    worktree_id: str,
    machine: str = "",
    session: str = "",
    head: str = "",
    project: str = "",
    origin: OriginIdentity | None = None,
) -> dict[str, Any]:
    """Build the full-identity payload dict (operator-confirmed Piece 2
    scope: the raw marker's identity fields plus project and UTC timestamp,
    destined for encryption instead of plaintext exposure). Only
    ``worktree_id`` and ``ts`` (a UTC ISO-8601 timestamp, second precision)
    are always present; the rest are omitted when the caller has no value,
    matching :func:`agent_worktrees.providers.attribution.build_marker`'s own
    conditional-field convention.
    """
    payload: dict[str, Any] = {
        "v": PAYLOAD_VERSION,
        "worktree_id": worktree_id,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if machine:
        payload["machine"] = machine
    if session:
        payload["session"] = session
    if head:
        payload["head"] = head
    if project:
        payload["project"] = project
    if origin is not None:
        payload["origin"] = dict(origin)
    return payload


def encrypt_identity_payload(
    payload: dict[str, Any], key: bytes | None = None, *, require_key: bool = False,
) -> str | None:
    """Encrypt *payload* (a JSON-serializable dict) under the resolved
    identity key (or the explicit candidate key); returns base64 of
    ``MAGIC || nonce || ciphertext+tag``. Explicit keys support a readiness
    probe before publishing new source configuration.

    Returns ``None`` when no key is configured or ``cryptography`` is
    unavailable unless *require_key* (or strict encrypted attribution
    enforcement) is active, in which case :class:`IdentityMarkerError` is
    raised to fail closed.
    """
    strict = require_key or (key is None and is_encrypted_identity_required())
    if key is not None:
        resolved: bytes | None = key
        diagnostic: str | None = None
    else:
        resolved, diagnostic = _resolve_active_identity_key_with_diagnostic()
    if resolved is None:
        if strict:
            if diagnostic:
                raise IdentityMarkerError(f"Encrypted PR attribution is required: {diagnostic}")
            raise IdentityMarkerError(
                "Encrypted PR attribution is required, but no shared identity key is available. "
                "Run `agent-worktrees identity-github refresh` (or `identity-vault setup`)."
            )
        return None
    try:
        plaintext = json.dumps(
            payload, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        nonce = secrets.token_bytes(NONCE_BYTES)
        ciphertext = _aesgcm(resolved).encrypt(nonce, plaintext, None)
        return base64.b64encode(MARKER_MAGIC + nonce + ciphertext).decode("ascii")
    except (IdentityMarkerError, TypeError, ValueError) as exc:
        if strict:
            raise IdentityMarkerError("Encrypted PR attribution is required, but encryption failed.") from exc
        log.warning("Encrypted PR attribution omitted: identity encryption failed.")
        return None


def decrypt_identity_payload(token_b64: str, key: bytes | None = None) -> dict[str, Any]:
    """Reverse :func:`encrypt_identity_payload`.

    Tries the supplied *key* or every key in :func:`load_identity_keys` (active
    key first, then historical rotated keys). Raises :class:`IdentityMarkerError`
    on a missing key, malformed token, or failed authentication tag.
    """
    invalid_tag: type[Exception]
    if os.name == "nt":
        from .identity_crypto_windows import IdentityCryptoError

        invalid_tag = IdentityCryptoError
    else:
        try:
            from cryptography.exceptions import InvalidTag as _CryptoInvalidTag  # type: ignore[import-not-found]
        except ImportError as exc:
            raise IdentityMarkerError("identity decoding requires the cryptography package") from exc
        invalid_tag = _CryptoInvalidTag
    candidate_keys = (key,) if key is not None else load_identity_keys()
    if not candidate_keys:
        from . import identity_github
        from .identity_vault import legacy_argv_override
        from .identity_vault_settings import configured

        if not os.environ.get(KEY_ENV_VAR) and identity_github.configured():
            raise IdentityMarkerError(
                "configured GitHub identity key unavailable -- run "
                "`agent-worktrees identity-github refresh` to populate the local cache"
            )
        override = legacy_argv_override()
        if not os.environ.get(KEY_ENV_VAR) and (override is not None or configured()):
            if override is None:
                raise IdentityMarkerError(
                    "configured shared vault key unavailable -- run agent-worktrees "
                    "identity-vault setup to refresh its selected protected cache"
                )
            raise IdentityMarkerError(
                "configured shared vault key unavailable -- explicitly populate or "
                "refresh its protected cache with agent-vault cache-populate --entry "
                "<the configured AGENT_WORKTREES_IDENTITY_VAULT_ENTRY, or "
                "Identity/PR-attribution when unset>"
            )
        raise IdentityMarkerError(
            "no identity key configured -- set "
            f"{KEY_ENV_VAR}, configure `identity-github setup`, or place one at {identity_key_path()}"
        )
    try:
        if len(token_b64) > 16384:
            raise ValueError("oversized token")
        blob = base64.b64decode(token_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise IdentityMarkerError("invalid identity token encoding") from exc
    if not blob.startswith(MARKER_MAGIC):
        raise IdentityMarkerError("not an identity-marker token (bad magic)")
    body = blob[len(MARKER_MAGIC):]
    if len(body) < NONCE_BYTES + 16:
        raise IdentityMarkerError("identity-marker token too short")
    nonce, ciphertext = body[:NONCE_BYTES], body[NONCE_BYTES:]
    plaintext: bytes | None = None
    for candidate in candidate_keys:
        try:
            plaintext = _aesgcm(candidate).decrypt(nonce, ciphertext, None)
            break
        except invalid_tag:
            continue
    if plaintext is None:
        raise IdentityMarkerError("invalid identity payload, wrong key, or tampered data")
    try:
        payload = json.loads(plaintext.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or type(payload.get("v")) is not int
            or payload["v"] != PAYLOAD_VERSION
            or not isinstance(payload.get("worktree_id"), str)
            or not payload["worktree_id"]
            or not isinstance(payload.get("ts"), str)
            or any(
                not isinstance(payload[field], str)
                for field in ("machine", "session", "head", "project")
                if field in payload
            )
        ):
            raise ValueError("invalid identity payload")
        if "origin" in payload:
            origin = payload["origin"]
            if (
                not isinstance(origin, dict)
                or set(origin) != {"worktree_id", "machine", "project"}
                or any(not isinstance(value, str) or not value for value in origin.values())
            ):
                raise ValueError("invalid origin identity")
        return payload
    except IdentityMarkerError:
        raise
    except (ValueError, UnicodeError, TypeError) as exc:
        raise IdentityMarkerError("invalid identity payload, wrong key, or tampered data") from exc


def identity_marker_field(
    *,
    worktree_id: str,
    machine: str = "",
    session: str = "",
    head: str = "",
    project: str = "",
    origin: OriginIdentity | None = None,
) -> str | None:
    """One-call convenience for a PR-marker publish site: build the
    full-identity payload and encrypt it, returning the ciphertext ready to
    fold into the marker's ``enc=`` field, or ``None`` when no identity key
    is configured (the layer is simply omitted -- a codename-mode marker is
    already correct without it, matching the ``root=`` field's own
    best-effort/optional shape).
    """
    payload = build_identity_payload(
        worktree_id=worktree_id,
        machine=machine,
        session=session,
        head=head,
        project=project,
        origin=origin,
    )
    return encrypt_identity_payload(payload)


def identity_marker_field_for_record(
    record: tracking.WorktreeRecord, *, project: str = "", head: str = "",
    this_machine: str = "",
) -> str | None:
    """``identity_marker_field`` convenience wrapper for a PR-marker publish
    site already holding a :class:`~agent_worktrees.tracking.WorktreeRecord`
    -- resolves ``worktree_id``/``machine`` from *record* and the live
    (not-yet-ended, else most-recent) session id the same way
    ``pr_ops.refresh_source_attribution`` already does locally. Never
    raises -- any failure degrades to omitting the field.
    """
    try:
        from .origin_identity import resolve_origin_identity
        from .record_machine_identity import execution_machine

        origin = resolve_origin_identity(record, project=project, this_machine=this_machine)
        session = ""
        if record.sessions:
            live = [item for item in record.sessions if not item.ended_at]
            session = (live[-1] if live else record.sessions[-1]).session_id
        return identity_marker_field(
            worktree_id=record.worktree_id,
            machine=execution_machine(record),
            session=session,
            head=head,
            project=project,
            origin=origin,
        )
    except (AttributeError, TypeError, ValueError):
        log.warning("Encrypted PR attribution omitted: source record is invalid.")
        return None


def _cli(argv: list[str] | None = None) -> int:
    """Minimal standalone CLI (``python -m agent_worktrees.identity_marker
    <verb>``) for key provisioning and reverse lookup -- deliberately NOT
    wired into ``__main__.py`` (at its own shrink-only line-count ceiling)
    for this initial slice. A full ``agent-worktrees identity`` subcommand
    can follow in a smaller, separate change if this proves useful enough to
    warrant the ceiling widen.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="agent_worktrees.identity_marker")
    sub = parser.add_subparsers(dest="verb", required=True)

    gen = sub.add_parser("generate", help="create a new identity key file")
    gen.add_argument("--path", default=None, help="explicit key file path")
    gen.add_argument("--force", action="store_true", help="overwrite an existing key")

    dec = sub.add_parser("decode", help="decrypt an enc=<token> marker value")
    dec.add_argument("token", help="the base64 token (the enc=<...> value)")

    args = parser.parse_args(argv)
    if args.verb == "generate":
        path = Path(args.path).expanduser() if args.path else None
        try:
            created = generate_identity_key(path, force=args.force)
        except IdentityMarkerError as exc:
            print(f"error: {exc}")
            return 1
        print(f"identity key written to {created}")
        return 0
    if args.verb == "decode":
        try:
            payload = decrypt_identity_payload(args.token)
        except IdentityMarkerError as exc:
            print(f"error: {exc}")
            return 1
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    return 1  # pragma: no cover - argparse enforces a known verb


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess, not coverage
    import sys

    raise SystemExit(_cli(sys.argv[1:]))
