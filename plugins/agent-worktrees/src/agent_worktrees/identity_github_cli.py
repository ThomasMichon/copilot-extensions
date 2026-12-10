"""CLI for the private GitHub repository PR-identity key carrier."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from . import identity_github as gh_id, identity_marker
from .providers import attribution as attr


def add_parsers(sub: Any) -> None:
    parser = sub.add_parser(
        "identity-github",
        help="Manage the shared private-GitHub-repo PR identity keyring",
    )
    verbs = parser.add_subparsers(dest="identity_github_command", required=True)

    st = verbs.add_parser("status", help="Inspect configured GitHub identity carrier and local cache")
    st.add_argument("--json", action="store_true")

    setup = verbs.add_parser("setup", help="Bind and cache a private GitHub repository identity keyring")
    setup.add_argument("--repo", required=True, help="Exact private GitHub owner/repo slug")
    setup.add_argument("--path", default=gh_id.DEFAULT_KEY_PATH, help="Keyring file path inside the repo")
    setup.add_argument("--host", default=gh_id.DEFAULT_HOST, help="GitHub hostname (default: github.com)")
    strict_group = setup.add_mutually_exclusive_group()
    strict_group.add_argument(
        "--require-encrypted", dest="require_encrypted", action="store_true", default=None,
        help="Fail closed on PR publish if encrypted attribution cannot be generated",
    )
    strict_group.add_argument(
        "--no-require-encrypted", dest="require_encrypted", action="store_false",
        help="Explicitly disable strict encrypted attribution enforcement",
    )
    setup.add_argument(
        "--initialize", action="store_true",
        help="First owner only: create the keyring file if absent in the private repo",
    )
    setup.add_argument(
        "--confirm-first-owner", action="store_true",
        help="Confirm this machine is creating the initial shared owner keyring",
    )
    setup.add_argument("--json", action="store_true")

    ref = verbs.add_parser("refresh", help="Refresh the local protected cache from the private repo")
    ref.add_argument("--json", action="store_true")

    rot = verbs.add_parser("rotate", help="Add a new active key while retaining prior keys for decoding")
    rot.add_argument("--json", action="store_true")

    ver = verbs.add_parser("verify", help="Verify cache-only encrypt/decrypt roundtrip (zero network)")
    ver.add_argument("--json", action="store_true")

    dec = verbs.add_parser("decode", help="Decrypt an enc=<token> value or full source-attribution marker")
    dec.add_argument("token", help="Base64 AWI1 token or HTML source-attribution comment")
    dec.add_argument("--json", action="store_true")


def _overrides() -> list[str]:
    conflicts: list[str] = []
    if os.environ.get(identity_marker.KEY_ENV_VAR):
        conflicts.append(identity_marker.KEY_ENV_VAR)
    return conflicts


def _extract_token(value: str) -> str:
    text = value.strip()
    if "<!--" in text:
        fields = attr.parse_marker(text)
        if not fields or not fields.get("enc"):
            raise ValueError("marker contains no enc= field")
        return fields["enc"]
    if text.startswith("enc="):
        return text[4:].strip()
    return text


def _verify_roundtrip() -> dict[str, Any]:
    cached = gh_id.load_cached_github_keyring()
    if cached is None:
        raise gh_id.IdentityGitHubError(
            "Shared GitHub PR identity cache is unavailable; run `agent-worktrees identity-github refresh`."
        )
    keys = gh_id.ordered_keys(*cached)
    payload = identity_marker.build_identity_payload(worktree_id="identity-readiness", machine="fixture")
    token = identity_marker.encrypt_identity_payload(payload, key=keys[0])
    if not token:
        raise gh_id.IdentityGitHubError("Encrypted identity roundtrip failed.")
    decoded = identity_marker.decrypt_identity_payload(token, key=keys[0])
    if decoded != payload:
        raise gh_id.IdentityGitHubError("Encrypted identity roundtrip mismatch.")
    return {
        "version": 1,
        "ready": True,
        "cache_only": True,
        "roundtrip": True,
        "key_count": len(keys),
    }


def cmd_identity_github(args: argparse.Namespace) -> int:
    verb = args.identity_github_command
    as_json = getattr(args, "json", False)
    try:
        if verb == "status":
            settings = gh_id.load_settings()
            cached = gh_id.load_cached_github_keyring(settings) if settings else None
            conflicts = _overrides()
            result = {
                "version": 1,
                "configured": settings is not None,
                "repo": settings["repo"] if settings else None,
                "path": settings["path"] if settings else None,
                "host": settings["host"] if settings else None,
                "require_encrypted": (
                    settings["require_encrypted"] if settings else False
                ) or gh_id.require_encrypted_configured(),
                "cache_ready": cached is not None,
                "active_kid": cached[0] if cached else None,
                "key_count": len(cached[1]) if cached else 0,
                "overrides": conflicts,
                "ready": bool(settings and cached and not conflicts),
            }
            if as_json:
                print(json.dumps(result, sort_keys=True))
            else:
                if result["ready"]:
                    print(
                        f"GitHub PR identity ready ({result['repo']}:{result['path']}, "
                        f"active={result['active_kid']}, keys={result['key_count']}, "
                        f"require_encrypted={result['require_encrypted']})."
                    )
                else:
                    print("GitHub PR identity not ready; inspect `identity-github status --json`.")
            return 0 if result["ready"] else 2

        if verb == "setup":
            conflicts = _overrides()
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            result = gh_id.setup_github_identity(
                args.repo,
                path=args.path,
                host=args.host,
                require_encrypted=args.require_encrypted,
                initialize=args.initialize,
                confirm_first_owner=args.confirm_first_owner,
            )
            _verify_roundtrip()
            if as_json:
                print(json.dumps(result, sort_keys=True))
            else:
                print(
                    f"GitHub PR identity {result['key']} and cached "
                    f"({result['repo']}:{result['path']}, active={result['active_kid']})."
                )
            return 0

        if verb == "refresh":
            conflicts = _overrides()
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            result = gh_id.refresh_github_identity()
            _verify_roundtrip()
            if as_json:
                print(json.dumps(result, sort_keys=True))
            else:
                print(
                    f"GitHub PR identity cache refreshed "
                    f"({result['repo']}:{result['path']}, active={result['active_kid']}, keys={result['key_count']})."
                )
            return 0

        if verb == "rotate":
            conflicts = _overrides()
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            result = gh_id.rotate_github_identity()
            _verify_roundtrip()
            if as_json:
                print(json.dumps(result, sort_keys=True))
            else:
                print(
                    f"GitHub PR identity rotated "
                    f"({result['repo']}:{result['path']}, active={result['active_kid']}, keys={result['key_count']})."
                )
            return 0

        if verb == "verify":
            conflicts = _overrides()
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            if not gh_id.configured():
                raise ValueError("run `agent-worktrees identity-github setup --repo <owner/repo>` first")
            result = _verify_roundtrip()
            if as_json:
                print(json.dumps(result, sort_keys=True))
            else:
                print(f"GitHub PR identity verified (cache-only roundtrip, keys={result['key_count']}).")
            return 0

        if verb == "decode":
            token = _extract_token(args.token)
            payload = identity_marker.decrypt_identity_payload(token)
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0

        raise ValueError(f"unsupported identity-github verb: {verb}")
    except (
        OSError, ValueError, RuntimeError, gh_id.IdentityGitHubError,
        identity_marker.IdentityMarkerError,
    ) as exc:
        if as_json:
            print(json.dumps({"version": 1, "ready": False, "error": str(exc)}), file=sys.stderr)
        else:
            print(f"identity-github: {exc}", file=sys.stderr)
        return 1
