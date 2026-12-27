"""Drain a finite lifecycle command's bytes inside the migration owner's tree."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from agent_procutil import no_window_kwargs

OUTPUT_BYTES = 1 << 20


def main(argv: list[str]) -> int:
    log_path, *command = argv
    with Path(log_path).open("ab") as log, tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                check=False, **no_window_kwargs(),
            )
        except OSError as error:
            log.write(f"{type(error).__name__}: {error}\n".encode("utf-8", errors="replace"))
            return 127
        finally:
            output.seek(0)
            data = output.read(OUTPUT_BYTES + 1)
            log.write(data[:OUTPUT_BYTES])
            if len(data) > OUTPUT_BYTES:
                log.write(b"\n-> lifecycle output truncated\n")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
