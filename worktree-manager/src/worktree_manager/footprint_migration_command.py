"""Drain a finite lifecycle command's bytes inside the migration owner's tree."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from agent_procutil import no_window_kwargs

OUTPUT_BYTES = 1 << 20


def main(argv: list[str]) -> int:
    output_path, *command = argv
    with Path(output_path).open("wb", buffering=0) as output:
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, **no_window_kwargs(),
            )
        except OSError as error:
            output.write(f"{type(error).__name__}: {error}\n".encode("utf-8", errors="replace"))
            return 127
        assert process.stdout is not None
        fd = process.stdout.fileno()

        def drain() -> None:
            remaining = OUTPUT_BYTES + 1
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                if remaining:
                    try:
                        chunk = chunk[:remaining]
                        remaining -= output.write(chunk) or 0
                    except (OSError, ValueError):
                        remaining = 0

        # A detached service may retain the pipe even after its launcher exits.
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        result = process.wait()
        reader.join(timeout=0.5)
        if not reader.is_alive():
            process.stdout.close()
        return result


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
