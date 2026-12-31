"""Error output for pull-request observation commands."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, NoReturn

from . import output
from .providers import ProviderError


def error_fields(
    error: ProviderError | ValueError | str, *, message_key: str = "error",
) -> dict[str, Any]:
    if isinstance(error, ProviderError):
        return {
            "ok": False, message_key: str(error), "error_kind": error.error_kind or "provider_error",
            "transient": error.transient,
            **{key: error.details[key] for key in ("exit_code", "stderr") if key in error.details},
        }
    return {"ok": False, message_key: str(error), "error_kind": "invalid_argument", "transient": False}


def watch_error(args: argparse.Namespace, error: ProviderError | ValueError | str) -> int:
    from .providers.observation_credentials import ObservationAdmissionDeferred
    if getattr(args, "read_admission", False) and getattr(args, "json", False) and isinstance(
        error, ObservationAdmissionDeferred,
    ):
        print(json.dumps(error.document(), allow_nan=False))
        return 3
    if getattr(args, "json", False):
        print(f"pr-watch: {error}", file=sys.stderr)
        target = {key: getattr(args, key) for key in ("repo", "pr") if getattr(args, key, None) is not None}
        print(json.dumps({**error_fields(error), **target}))
    else:
        output.err(f"pr-watch: {error}")
    return 3 if isinstance(error, ProviderError) else 2


class WatchArgumentParser(argparse.ArgumentParser):
    def __init__(self, *, json_errors: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.json_errors = json_errors

    def error(self, message: str) -> NoReturn:
        if self.json_errors:
            # Argparse can include raw argument values in its error text.
            print(json.dumps(error_fields("Invalid pr-watch arguments; see usage.")))
        super().error(message)
