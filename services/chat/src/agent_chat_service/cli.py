"""Installed standalone client; explicit configuration never adopts a native session."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from . import __version__
from .client import Client, ClientError, TextOutput, emit
from .store import ChatError, MAX_BODY_BYTES, strict_json
from .transport import GatewayTransport

SCAN_CAPABILITY = {
    "schema": "agent-chat.scan-capability", "version": 1, "operation": "scan",
    "request_file": "-",
    "max_request_bytes": 65536, "max_response_bytes": 1048576,
    "max_channels": 16, "max_events": 100, "max_timeout": 300, "max_batch_ms": 5000,
}


def configured(path: str | None) -> Client:
    if not path:
        raise ClientError("invalid_configuration", "Provide an explicit nonsecret client configuration file.")
    with Path(path).open("rb") as stream:
        config = strict_json(stream.read(MAX_BODY_BYTES + 1))
    if (not isinstance(config, dict)
            or not {"schema", "version", "actor", "state_dir"} <= set(config)
            or set(config) - {
                "schema", "version", "endpoint", "endpoint_dir", "actor", "state_dir",
                "token_command", "request_command",
            }
            or config["schema"] != "agent-chat.client" or type(config["version"]) is not int
            or config["version"] != 1 or not isinstance(config["state_dir"], str)):
        raise ClientError("invalid_configuration", "Invalid client configuration schema or fields.")
    return Client(GatewayTransport(config), config["actor"], config["state_dir"])


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="strict", newline="\n")
    from .cli_convergence import (
        FormattedReadStream,
        augment_chat_parser,
        convergence_enabled,
        emit_chat_formatted,
        maybe_handle_chat_dry_run,
        maybe_record_chat_artifact,
        resolve_effective_request_id,
        rewrite_legacy_argv,
    )

    argv = rewrite_legacy_argv(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="Explicit nonsecret client JSON; no ambient home fallback")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("catalog", help="Inspect this installed client's exact offline invocation")
    workspace = sub.add_parser("workspace", help="Resolve trusted host initialization without adopting Chat")
    workspace.add_argument("--request-file", choices=["-"], required=True)
    sub.add_parser("status", help="Inspect local pending metadata without network or credentials")
    for name in ("join", "leave", "post", "read", "wait", "members",
                 "collaborate", "thread", "inbox"):
        child = sub.add_parser(name)
        child.add_argument("channel")
        if name == "post":
            child.add_argument("text", nargs="?", default="-")
            child.add_argument("--request-id", required=True)
        elif name == "read":
            child.add_argument("--limit", type=int, default=10)
        elif name == "wait":
            child.add_argument("--timeout", type=float, default=300)
            child.add_argument("--batch-ms", type=int, default=250)
        elif name == "members":
            child.add_argument("--limit", type=int)
            child.add_argument("--after")
        elif name == "collaborate":
            child.add_argument("--request-id", required=True)
            child.add_argument("--request-file", choices=["-"], required=True)
        elif name in {"thread", "inbox"}:
            if name == "thread":
                child.add_argument("event_id", type=int)
            child.add_argument("--request-file", choices=["-"])
            child.add_argument("--limit", type=int)
    sub.add_parser("resolve").add_argument("codename")
    scan = sub.add_parser("scan")
    controls = scan.add_mutually_exclusive_group(required=True)
    controls.add_argument("--describe", action="store_true")
    controls.add_argument("--request-file", choices=["-"])
    augment_chat_parser(sub)
    args = parser.parse_args(argv)
    try:
        raw_fmt = getattr(args, "out_format", None)
        if raw_fmt is not None and not convergence_enabled():
            raise ClientError("killswitch_tripped", "--format is disabled by killswitch.")
        dry_plan = maybe_handle_chat_dry_run(args, configured, max_body_bytes=MAX_BODY_BYTES)
        if dry_plan is not None:
            emit(dry_plan, sys.stdout)
            return 0
        if args.command == "catalog":
            from .catalog import installed_catalog
            emit(installed_catalog(), sys.stdout)
            return 0
        if args.command == "scan" and args.describe:
            emit_chat_formatted(
                "scan_describe",
                SCAN_CAPABILITY,
                raw_fmt=raw_fmt,
                default_emit=emit,
                stream=sys.stdout,
            )
            return 0
        if args.command == "workspace":
            from .workspace import resolve_workspace
            fields = strict_json(sys.stdin.buffer.read(MAX_BODY_BYTES + 1))
            if (not isinstance(fields, dict) or set(fields) != {
                    "schema", "version", "session_id", "cwd", "worktrees_command",
                } or fields["schema"] != "agent-chat.workspace-request"
                    or type(fields["version"]) is not int or fields["version"] != 1):
                raise ClientError("invalid_initialization", "Invalid trusted workspace initialization request.")
            result = resolve_workspace(
                worktrees_command=fields["worktrees_command"],
                session_id=fields["session_id"], cwd=fields["cwd"],
            )
            emit(result, sys.stdout)
            return 0
        client = configured(args.config)
        if args.command == "status":
            result = client.status()
        elif args.command == "join":
            result = client.join(args.channel)
        elif args.command == "leave":
            result = client.leave(args.channel)
        elif args.command == "post":
            req_id = resolve_effective_request_id(args)
            text = args.text
            if text == "-":
                text = sys.stdin.buffer.read(8193).decode("utf-8")
            result = client.post(args.channel, text, req_id)
            transport_id = str(getattr(getattr(client, "transport", None), "identity", "") or "")
            maybe_record_chat_artifact(
                args.channel, req_id, result, transport_identity=transport_id
            )
        elif args.command == "collaborate":
            req_id = resolve_effective_request_id(args)
            fields = strict_json(sys.stdin.buffer.read(MAX_BODY_BYTES + 1))
            if not isinstance(fields, dict) or set(fields) != {"text", "collaboration"}:
                raise ClientError("invalid_request", "Provide exactly text and collaboration.")
            result = client.post(
                args.channel, fields["text"], req_id, collaboration=fields["collaboration"],
            )
            transport_id = str(getattr(getattr(client, "transport", None), "identity", "") or "")
            maybe_record_chat_artifact(
                args.channel, req_id, result, transport_identity=transport_id
            )
        elif args.command in {"thread", "inbox"}:
            fields = strict_json(sys.stdin.buffer.read(MAX_BODY_BYTES + 1)) if args.request_file else {}
            allowed = {"epoch", "head", "after", "max_bytes", "limit"}
            if args.command == "inbox":
                allowed |= {"recent_after", "recent_limit"}
            if not isinstance(fields, dict) or fields.keys() - allowed:
                raise ClientError("invalid_request", "Invalid collaboration view controls.")
            if args.limit is not None:
                if "limit" in fields:
                    raise ClientError("invalid_request", "Provide limit only once.")
                fields["limit"] = args.limit
            result = (
                client.thread(args.channel, args.event_id, **fields) if args.command == "thread"
                else client.inbox(args.channel, **fields)
            )
        elif args.command == "read":
            out_stream: TextOutput = (
                FormattedReadStream(sys.stdout, raw_fmt=raw_fmt)
                if raw_fmt in ("jsonl", "table")
                else sys.stdout
            )
            client.read(args.channel, out_stream, limit=args.limit)
            return 0
        elif args.command == "scan":
            fields = strict_json(sys.stdin.buffer.read(MAX_BODY_BYTES + 1))
            if not isinstance(fields, dict) or set(fields) - {
                "epoch", "after", "limit", "timeout", "batch_ms",
            }:
                raise ClientError("invalid_request", "Invalid metadata scan controls.")
            result = client.scan(**fields)
        elif args.command == "resolve":
            result = client.resolve(args.codename)
        elif args.command == "members":
            result = client.members(args.channel, limit=args.limit, after=args.after)
        else:
            result = client.wait(args.channel, timeout=args.timeout, batch_ms=args.batch_ms)
        emit_chat_formatted(
            args.command,
            result,
            raw_fmt=raw_fmt,
            default_emit=emit,
            stream=sys.stdout,
        )
        return 0
    except (ClientError, ChatError) as error:
        emit(error.as_dict(), sys.stderr)
        return 1
    except (OSError, ValueError, UnicodeError) as error:
        emit({"error": "client_io", "message": f"Client operation failed: {type(error).__name__}."}, sys.stderr)
        return 1
    except KeyboardInterrupt:
        emit({"error": "interrupted", "message": "Operation interrupted; retain any unconfirmed original."}, sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
