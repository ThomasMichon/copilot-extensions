"""Fixed retained-foundation admission; no queue mutation or construction recipe."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from . import foundation_state
from .foundation_inputs import check_health, inspect
from .participant import borrowed_custody


def admit(
    *, root: Path, source_hash: str, source: Path | None = None,
) -> foundation_state.FoundationOperation:
    """Read the canonical queue and begin progress under the native owner's witness."""
    custody = borrowed_custody(root=root)
    if custody is None:
        raise foundation_state.FoundationStateError("foundation admission requires live inherited custody")
    with custody:
        check_health()
        if source is not None:
            selected = inspect(source)
            if selected.digest != source_hash or any(
                root.is_relative_to(path) for path in selected.packages
            ):
                raise foundation_state.FoundationStateError(
                    "foundation admission source differs from its verified inventory",
                )
        return foundation_state.begin(root, source_hash, custody)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source-hash", required=True)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    operation = admit(root=args.root, source_hash=args.source_hash, source=args.source)
    document = {"schema": foundation_state.SCHEMA, "version": foundation_state.VERSION, **asdict(operation)}
    if document["recovery_authority"] is None and document["released_at"] is None:
        document.pop("recovery_authority")
        document.pop("released_at")
    print(json.dumps(document, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
