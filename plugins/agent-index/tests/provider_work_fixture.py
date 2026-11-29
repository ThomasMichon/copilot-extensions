"""Strict provider fixture with independently audited mock backend work."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from test_provider_acquisition import acquisition_receiver
from test_provider_delta import Receiver
from test_provider_hints import hint_receiver

WORK_BACKEND = r"""
if config.get("work_backend"):
    from contextlib import nullcontext
    import time
    import httpx
    from agent_index.indexing.work_counts import measure_work, observe_acquisition
    from agent_index.sources.good_citizen_http import GoodCitizenSession
    from agent_index.sources.provider_observations import snapshot_work_observation

    assert not any(name in sys.modules for name in ("lancedb", "numpy", "torch"))
    with measure_work() if config.get("work_emit") else nullcontext(None) as measured:
        metadata = args.verb == "content-current-commit"
        purpose = "metadata" if metadata else "item_body"
        entries = response.get("upserts", response.get("entries", []))
        payload = {"metadata": True} if metadata else {"items": [
            {"source": entry.get("source", canonical), "body": entry.get("content")}
            for entry in entries if isinstance(entry, dict)
        ]}

        backend_attempts = [0]
        def backend(request):
            backend_attempts[0] += 1
            status = 503 if config.get("work_retry") and backend_attempts[0] == 1 else 200
            result = httpx.Response(
                status, json=payload if status == 200 else {"error": "temporary"},
                headers={"Retry-After": "0"} if status == 503 else {},
            )
            with (root / "work-http.jsonl").open("a") as stream:
                stream.write(json.dumps({
                    "verb": args.verb, "purpose": purpose, "bytes": len(result.content),
                    "records": payload.get("items") if status == 200 else None, "status": status,
                }) + "\n")
            return result

        with httpx.Client(
            base_url="https://forge.example.invalid", transport=httpx.MockTransport(backend),
            trust_env=False,
        ) as client:
            session = GoodCitizenSession(
                base_url="https://forge.example.invalid", client=client,
                min_interval_s=0, max_retries=1 if config.get("work_retry") else 0,
                retry_statuses={503},
            )
            returned = session.get_json("/fixture", purpose=purpose).data
        if not metadata:
            if not returned["items"]:
                observe_acquisition(canonical)
            for item in returned["items"]:
                parsed = observe_acquisition(item["source"])
                if parsed is not None and (item["body"] is None or isinstance(item["body"], str)):
                    parsed.item_body_records += 1
        failure = config.get("work_failure")
        if failure == "nonzero":
            sys.stderr.write("backend failed after request")
            sys.exit(7)
        if failure == "json":
            print('{"incomplete":')
            sys.exit(0)
        if failure == "timeout":
            time.sleep(10)
        if measured is not None:
            value = snapshot_work_observation(measured, canonical)
            if isinstance(value, dict):
                value.update(config.get("work_override", {}))
            response = {**response, "work_observation": value}
"""


def work_receiver(tmp_path: Path, *, paged: bool = False, hinted: bool = False) -> Receiver:
    if hinted:
        receiver = hint_receiver(tmp_path, paged=paged)
    elif paged:
        receiver = cast(Callable[[Path], Receiver], acquisition_receiver)(tmp_path)
    else:
        receiver = Receiver(tmp_path)
    script = receiver.script.read_text()
    marker = "print(json.dumps(response))"
    assert script.count(marker) == 1
    receiver.script.write_text(
        script.replace(marker, WORK_BACKEND + "\n" + marker), encoding="utf-8"
    )
    receiver.config.update(work_backend=True, work_emit=True)
    receiver.config["metadata"]["source_delta"]["work_observation_versions"] = [1]
    return receiver


def http_audit(root: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (root / "work-http.jsonl").read_text().splitlines()]
