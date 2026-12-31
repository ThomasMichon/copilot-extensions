"""Exact ADO branch reads using the existing native observation transport."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from .azure_observation_reads import AdoReader
from .base import ProviderError
from .observation_credentials import CredentialSource


def observe(
    provider: Any, repo: str, branch: str, *, api_base: str = "", token: str | None = None,
    credential_source: CredentialSource | None = None,
) -> dict[str, str]:
    if not api_base:
        raise ProviderError("Azure DevOps branch observation needs the org URL")
    project, name = provider._split_repo(repo)
    branch = branch.removeprefix("refs/heads/")
    if (not branch or branch.startswith("refs/")
            or any(ord(char) < 33 for char in branch)):
        raise ProviderError("Branch observation needs a nonempty branch name")
    endpoint = api_base.rstrip("/")
    url = (f"{endpoint}/{quote(project, safe='')}/_apis/git/repositories/"
           f"{quote(name, safe='')}/refs?filter={quote('heads/' + branch, safe='')}"
           "&api-version=7.1")
    if credential_source is not None:
        if token is not None:
            raise ProviderError("Typed branch observation cannot be combined with a raw token")
        reader = AdoReader(provider, repo, 0, endpoint, None, credential_source=credential_source)
        data, _ = reader.json(url)
    else:
        auth, error = provider._auth_header(token)
        if error:
            raise ProviderError(error)
        status, body = provider._rest_call("GET", url, auth)
        if status != 200:
            raise ProviderError(f"ADO branch observation returned HTTP {status}")
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise ProviderError("ADO branch observation returned invalid JSON") from exc
    try:
        values = data["value"]
        if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
            raise ValueError("malformed refs")
        matches = [row for row in values if row.get("name") == "refs/heads/" + branch]
        sha = matches[0].get("objectId", "") if len(matches) == 1 else ""
        if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", sha) or sha == "0" * 40:
            raise ValueError("missing exact branch tip")
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError("ADO branch observation did not return one exact valid branch tip") from exc
    return {"head_sha": sha.lower(), "repository": repo, "branch": branch}
