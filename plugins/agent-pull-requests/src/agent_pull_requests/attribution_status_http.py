"""Bound a read-only provider request across connect, headers and body."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .attribution_recovery_proof import _event_object, mapping
from .protocol_base import validate_endpoint_url

_READ = """\
import json, sys, urllib.request

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

url, headers, idle = json.load(sys.stdin)
request = urllib.request.Request(url, headers=headers, method="GET")
with urllib.request.build_opener(NoRedirect()).open(request, timeout=idle) as response:
    data = response.read(1048577)
    if response.status != 200 or len(data) > 1048576:
        sys.exit(1)
    sys.stdout.buffer.write(data)
"""


def read_json(url: str, headers: dict[str, str], deadline: float) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {}
    try:
        request = json.dumps([validate_endpoint_url(url), headers, min(5.0, remaining)]).encode()
        result = subprocess.run(
            [sys.executable, "-I", "-c", _READ], cwd=Path(sys.executable).resolve().parent,
            input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=max(0.001, deadline - time.monotonic()), check=False, **no_window_kwargs(),
        )
        if result.returncode == 0 and time.monotonic() < deadline:
            return mapping(json.loads(result.stdout, object_pairs_hook=_event_object))
    except (OSError, RuntimeError, ValueError, RecursionError, subprocess.SubprocessError):
        pass
    return {}
