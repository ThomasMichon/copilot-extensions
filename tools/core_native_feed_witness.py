"""Verify guarded resolution without exposing native lock URLs or inputs."""
from __future__ import annotations

from datetime import datetime
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit

import installer_dependency_policy as dependencies
import installer_wheel_acquisition as acquisition
import installer_wheel_inputs as inspection
from core_native_feed_errors import GuardedSelectionError, GuardedWitnessError
from core_native_feed_seed import require_selected_seeds
from packaging.utils import canonicalize_name

_Record = dict[str, Any]


def lock_witness_offers(
    content: bytes, selected: Sequence[Mapping[str, Any]], witness: _Record, deadline: float,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Bind all lock rows to their exact offers before any further acquisition."""
    try:
        document = dependencies._toml_parser().loads(content.decode("utf-8"))
        offered, served = witness["offered"], set(witness["served"])
        selected_keys = {(item["name"], item["filename"], item["sha256"]) for item in selected}
        locked_keys: set[tuple[str, str, str]] = set()
        matches: dict[str, list[str]] = {}
        observed: dict[str, str] = {}
        for package in document.get("packages", []):
            name = canonicalize_name(package["name"], validate=True)
            for wheel in package["wheels"]:
                inspection._check_deadline(deadline)
                url = wheel["url"]
                filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
                item = offered.get(url)
                if item is None:
                    if not any(row["filename"] == filename for row in offered.values()):
                        raise GuardedWitnessError("WITNESS_EXTRA_FILE", "lock names an unoffered wheel")
                    raise GuardedWitnessError("WITNESS_MISSING", "lock URL has no matching offer")
                hashes = wheel.get("hashes")
                if not isinstance(hashes, dict) or not isinstance(hashes.get("sha256"), str):
                    raise GuardedWitnessError("WITNESS_MISSING", "lock wheel lacks a SHA-256 witness")
                digest = "sha256:" + hashes["sha256"]
                if item["sha256"] != digest:
                    raise GuardedWitnessError("WITNESS_HASH_MISMATCH", "lock and offered digests differ")
                if filename != item["filename"]:
                    raise GuardedWitnessError("WITNESS_CANDIDATE_SET_MISMATCH", "lock and offer name different wheels")
                key = (name, filename, digest)
                locked_keys.add(key)
                if key in selected_keys:
                    matches.setdefault(name, []).append(url)
                    if url in served:
                        observed[name] = url
        if not selected_keys <= locked_keys or len({key[0] for key in selected_keys}) != len(selected_keys):
            raise GuardedWitnessError("WITNESS_CANDIDATE_SET_MISMATCH", "selected and locked wheel sets differ")
        require_selected_seeds(witness.get("held_wheels", {}), selected)
        return matches, observed
    except GuardedSelectionError:
        raise
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise GuardedWitnessError("WITNESS_MISSING", "guarded native lock lacks its candidate witness") from None


def verify_lock_witness(
    content: bytes, selected: Sequence[Mapping[str, Any]], witness: _Record, deadline: float,
) -> dict[str, str]:
    """Require every lock URL to be offered locally and every selected wheel served."""
    matches, observed = lock_witness_offers(content, selected, witness, deadline)
    if matches.keys() != observed.keys():
        raise GuardedWitnessError("WITNESS_MISSING", "selected wheel has no served witness")
    return observed


def verify_guarded_cutoffs(
    selected: Sequence[Mapping[str, Any]], urls: Mapping[str, str], witness: _Record,
    cutoffs: Mapping[str, datetime], *, deadline: float,
) -> None:
    """Reapply the acquisition owner's file-admission rules to the held selection."""
    for item in selected:
        inspection._check_deadline(deadline)
        try:
            url = urls[item["name"]]
            row = witness["offered"][url]
            admitted = witness["admitted"][url]
            cutoff = cutoffs[item["name"]]
            if not isinstance(cutoff, datetime) or cutoff.tzinfo is None:
                raise GuardedSelectionError("guarded selection lacks a valid cutoff")
            entry = {
                "filename": row["filename"], "url": url,
                "hashes": {"sha256": row["sha256"].removeprefix("sha256:")},
                "upload-time": admitted["upload-time"], "requires-python": admitted["requires-python"],
                "yanked": admitted["yanked"], "withdrawn": admitted["withdrawn"],
            }
        except (KeyError, TypeError, AttributeError):
            raise GuardedSelectionError("guarded selection lacks file-admission evidence") from None
        acquisition._selected([entry], dict(item), url, cutoff)
