"""Small HTTP client used by the CLI and zdd cutover orchestration."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import httpx

from .indexing.change_hints import ChangeHints
from .indexing.change_hints_contract import require_intake_v1, validate_scope
from .hosted_query_contract import (
    DETAILED_VERSION as DETAILED_QUERY_VERSION,
    VALID_SEARCH_MODES,
    VERSION as QUERY_VERSION,
    require_hosted_query_version,
    validate_hosted_query_response,
)

if TYPE_CHECKING:
    from .indexing.point_hints import PointChangeHints


class AgentIndexClient:
    """Synchronous client for the local agent-index service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 120.0,
        installation_id: str | None = None,
        instance_token: str | None = None,
        transaction_token: str | None = None,
        read_headers: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.installation_id = (
            os.environ.get("AGENT_INDEX_INSTALLATION_ID", "")
            if installation_id is None
            else installation_id
        )
        self.instance_token = instance_token
        self.transaction_token = transaction_token
        self.read_headers = read_headers

    def _request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        filtered_params = (
            {key: value for key, value in params.items() if value is not None}
            if params is not None
            else None
        )
        read_request = (
            method == "GET"
            and path in {"/health", "/status", "/search", "/similar", "/clusters"}
        ) or (method == "POST" and path in {"/search", "/similar"})
        if self.read_headers is not None and not read_request:
            raise RuntimeError("authenticated HTTP read clients cannot perform lifecycle operations")
        with httpx.Client(
            timeout=self.timeout, trust_env=self.read_headers is None, follow_redirects=False,
        ) as client:
            headers = {"X-Agent-Index-Installation-Id": self.installation_id}
            headers.update(self.read_headers or {})
            if self.instance_token is not None:
                headers["X-Agent-Index-Instance-Token"] = self.instance_token
            if self.transaction_token is not None:
                headers["X-Agent-Index-Transaction-Token"] = self.transaction_token
            response = client.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                params=filtered_params,
                headers=headers,
            )
            response.raise_for_status()
            if not response.content:
                return {}
            data = response.json()
            return data if isinstance(data, dict) else {"data": data}

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status")

    def reindex(
        self, *, source: str | None = None, full: bool = False,
        change_hints: ChangeHints | None = None,
    ) -> dict[str, Any]:
        """Enqueue ordinary work or negotiate lossless durable hint intake.

        A hinted request never falls back to the legacy endpoint, including
        after a provider rollback or an unknown acceptance outcome.
        """
        if change_hints is None:
            return self._request("POST", "/reindex", json={"source": source, "full": full})
        validate_scope(source, full, change_hints)
        require_intake_v1(self.health())
        result = self._request("POST", "/reindex/hints", json={
            "source": source, "full": False, "change_hints": change_hints.to_dict(),
        })
        if type(result.get("accepted")) is not bool:
            raise RuntimeError("Receiver returned invalid hint receipt; acceptance outcome unknown")
        if result.get("accepted") is True:
            try:
                task = result["task"]
                stored = ChangeHints.from_dict(task["change_hints"])
                if task["source"] != source or task["full"] is not False:
                    raise ValueError("Unexpected accepted scope")
                if stored.union(change_hints) != stored:
                    raise ValueError("Missing accepted identities")
            except (KeyError, TypeError, ValueError):
                raise RuntimeError(
                    "Receiver did not confirm required hints; acceptance outcome unknown"
                ) from None
        return result

    def reindex_points(self, change_hints: PointChangeHints) -> dict[str, Any]:
        """Require selected point admission without migrating ordinary callers."""
        from .indexing.point_hints import PointChangeHints
        from .indexing.point_service_contract import (
            require_point_admission, validate_point_receipt,
        )

        if type(change_hints) is not PointChangeHints:
            raise ValueError("change_hints must be a PointChangeHints value")
        installation, instance = self.installation_id, self.instance_token
        require_point_admission(
            self.health(), change_hints.scope,
            installation_id=installation, instance_token=instance,
        )
        try:
            result = self._request("POST", "/reindex/hints", json={
                "source": change_hints.source, "full": False,
                "change_hints": change_hints.to_dict(), "required_point_service_version": 1,
            })
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(
                "Required point submission failed; acceptance outcome unknown; do not replay"
            ) from exc
        validate_point_receipt(
            result, change_hints, installation_id=installation, instance_token=instance,
        )
        return result

    def search(
        self,
        query: str,
        *,
        limit: int,
        source: str | None,
        language: str | None,
        repo: str | None,
        file_path_glob: str | None = None,
        labels: list[str] | None = None,
        camera: list[str] | None = None,
        voice: list[str] | None = None,
        model: str | None = None,
        include_metadata: bool = False,
        mode: str | None = None,
        include_execution: bool = False,
    ) -> dict[str, Any]:
        """Use richer selectors or search modes only through a compatible receiver."""
        if type(include_execution) is not bool:
            raise TypeError("include_execution must be a bool")
        if mode is not None and (type(mode) is not str or mode not in VALID_SEARCH_MODES):
            raise ValueError(f"Invalid search mode: {mode!r}")
        if mode is not None or include_execution:
            return self._query_read(
                "/search",
                {
                    "query": query, "limit": limit, "source": source, "language": language,
                    "repo": repo, "file_path_glob": file_path_glob, "labels": labels,
                    "camera": camera, "voice": voice, "model": model,
                    "mode": "hybrid" if mode is None else mode,
                },
                include_metadata=include_metadata,
                contract_version=DETAILED_QUERY_VERSION,
            )
        if include_metadata or any(value is not None for value in (
            file_path_glob, labels, camera, voice, model,
        )):
            return self._query_read("/search", {
                "query": query, "limit": limit, "source": source, "language": language,
                "repo": repo, "file_path_glob": file_path_glob, "labels": labels,
                "camera": camera, "voice": voice, "model": model,
            }, include_metadata=include_metadata)
        return self._request(
            "GET",
            "/search",
            params={
                "q": query,
                "limit": limit,
                "source": source,
                "language": language,
                "repo": repo,
            },
        )

    def similar(
        self,
        chunk_id: str,
        *,
        limit: int,
        source: str | None,
        min_score: float | None = None,
        language: str | None = None,
        file_path_glob: str | None = None,
        repo: str | None = None,
        labels: list[str] | None = None,
        camera: list[str] | None = None,
        voice: list[str] | None = None,
        include_metadata: bool = False,
    ) -> dict[str, Any]:
        """Retain legacy reads unless an explicitly richer request is selected."""
        if include_metadata or any(value is not None for value in (
            min_score, language, file_path_glob, repo, labels, camera, voice,
        )):
            return self._query_read("/similar", {
                "chunk_id": chunk_id, "limit": limit, "source": source,
                "min_score": 0.0 if min_score is None else min_score,
                "language": language, "file_path_glob": file_path_glob, "repo": repo,
                "labels": labels, "camera": camera, "voice": voice,
            }, include_metadata=include_metadata)
        return self._request(
            "GET",
            "/similar",
            params={"id": chunk_id, "limit": limit, "source": source},
        )

    def _query_read(
        self,
        path: str,
        body: dict[str, Any],
        *,
        include_metadata: bool,
        contract_version: int = QUERY_VERSION,
    ) -> dict[str, Any]:
        require_hosted_query_version(self.health(), contract_version)
        result = self._request("POST", path, json={
            "query_contract_version": contract_version,
            "include_metadata": include_metadata,
            **body,
        })
        validate_hosted_query_response(
            result,
            include_metadata=include_metadata,
            expected_version=contract_version,
        )
        return result

    def clusters(
        self,
        *,
        source: str | None,
        bucket: str | None,
        model: str | None,
        exact_dupes_only: bool,
        limit: int,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/clusters",
            params={
                "source": source,
                "bucket": bucket,
                "model": model,
                "exact_dupes_only": exact_dupes_only,
                "limit": limit,
            },
        )

    def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
        return self._request(
            "POST",
            "/drain",
            {"timeout": timeout, "poll": poll, "force": force},
        )

    def undrain(self) -> dict[str, Any]:
        return self._request("POST", "/undrain")

    def shutdown(self) -> dict[str, Any]:
        return self._request("POST", "/shutdown")

    def promote(self) -> dict[str, Any]:
        return self._request("POST", "/promote")

    def adopt_relay(self) -> dict[str, Any]:
        return self._request("POST", "/adopt-relay")
