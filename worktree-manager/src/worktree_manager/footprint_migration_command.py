"""Route lifecycle command output inside the migration owner's tree."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

OUTPUT_BYTES = 1 << 20


def _exit_status(result: int) -> int:
    if result < 0 and os.name == "posix":
        print(f"lifecycle-signal:{-result}")
        return 0
    return result


def main(argv: list[str]) -> int:
    output_mode, output_path, *command = argv
    durable_output = output_mode == "append"
    with Path(output_path).open("ab" if durable_output else "wb", buffering=0) as output:
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL,
                stdout=output if durable_output else subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            output.write(f"{type(error).__name__}: {error}\n".encode("utf-8", errors="replace"))
            return 127
        if durable_output:
            return _exit_status(process.wait())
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

        # An inherited pipe must not keep the finite command's wrapper alive.
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        result = process.wait()
        reader.join(timeout=0.5)
        if not reader.is_alive():
            process.stdout.close()
        return _exit_status(result)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
