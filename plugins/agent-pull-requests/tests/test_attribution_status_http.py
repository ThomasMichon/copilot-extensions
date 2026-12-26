"""The status-read deadline includes a response that never becomes idle."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agent_pull_requests.attribution_status_http import read_json


@pytest.mark.parametrize("slow", [False, True])
def test_status_read_deadline_bounds_non_idle_body(slow: bool) -> None:
    entered = threading.Event()
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            entered.set()
            if slow:
                while not stop.wait(0.03):
                    try:
                        self.wfile.write(b" ")
                        self.wfile.flush()
                    except OSError:
                        break
            else:
                self.wfile.write(b'{"state":"pending"}')

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 2.0
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        start = time.monotonic()
        try:
            result = read_json(f"http://127.0.0.1:{server.server_port}/status", {}, start + 1.5)
            assert entered.is_set()
            assert result == ({} if slow else {"state": "pending"})
            assert time.monotonic() - start < 2.5
        finally:
            stop.set()
            thread.join(timeout=3)
