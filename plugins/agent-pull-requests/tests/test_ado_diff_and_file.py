"""Focused tests for ADO unified diff synthesis, merge-base metadata, and bounded `file` reads."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_azure_devops_diff import fetch_ado_diff
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken
from agent_pull_requests.protocol_file_helpers import (
    filter_unified_diff_by_paths,
    normalize_file_path,
    validate_file_bounds,
    validate_file_ref,
)
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig


class _LoopbackServer:
    def __init__(
        self,
        handler_fn: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]],
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def _dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append((self.command, self.path, hdrs, raw))
                status, resp_headers, body = handler_fn(self.command, self.path, hdrs, raw)
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._dispatch()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _json_resp(status: int, payload: Any) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


def _blob_resp(raw: bytes, *, ct: str = "application/octet-stream") -> tuple[int, dict[str, str], bytes]:
    return 200, {"Content-Type": ct}, raw


def test_path_ref_and_bounds_validation_and_diff_path_filter() -> None:
    assert normalize_file_path("/src/app.py") == "src/app.py"
    assert normalize_file_path("docs/My File.md") == "docs/My File.md"
    for bad in ("", "/", "dir/", "../secret.txt", "a/../b.py", "a\\b.py", "a\x00b"):
        with pytest.raises(ValueError):
            normalize_file_path(bad)

    assert validate_file_ref("HEAD") == ("head", False)
    assert validate_file_ref("base") == ("base", False)
    assert validate_file_ref("target") == ("target", False)
    sha = "A" * 40
    assert validate_file_ref(sha) == ("a" * 40, True)
    for bad_ref in ("", "main", "HEAD~1", "abc123", "z" * 40):
        with pytest.raises(ValueError):
            validate_file_ref(bad_ref)

    assert validate_file_bounds(max_bytes=1024, start_line=2, end_line=5) == (1024, 2, 5)
    with pytest.raises(ValueError):
        validate_file_bounds(max_bytes=0)
    with pytest.raises(ValueError):
        validate_file_bounds(max_bytes=2_000_000)
    with pytest.raises(ValueError):
        validate_file_bounds(start_line=5, end_line=2)

    multi_diff = (
        'diff --git a/src/a.py b/src/a.py\n'
        '--- a/src/a.py\n'
        '+++ b/src/a.py\n'
        '@@ -1 +1 @@\n'
        '-old\n'
        '+new\n'
        'diff --git "a/docs/My File.md" "b/docs/My File.md"\n'
        '--- "a/docs/My File.md"\n'
        '+++ "b/docs/My File.md"\n'
        '@@ -1 +1 @@\n'
        '-x\n'
        '+y\n'
    )
    filtered = filter_unified_diff_by_paths(multi_diff, ("docs/My File.md",))
    assert "My File.md" in filtered
    assert "src/a.py" not in filtered


def test_ado_diff_synthesis_lineage_renames_deletes_binary_oversize_and_path_filter() -> None:
    src_sha = "1" * 40
    tgt_sha = "2" * 40
    common_sha = "3" * 40

    blobs: dict[tuple[str, str], bytes] = {
        ("/src/edit.py", common_sha): b"line1\nold\nline3",
        ("/src/edit.py", src_sha): b"line1\nnew\nline3",
        ("/src/added.py", src_sha): b"hello\nworld\n",
        ("/src/removed.py", common_sha): b"bye\n",
        ("/src/old_name.py", common_sha): b"def f():\n    return 1\n",
        ("/src/new_name.py", src_sha): b"def f():\n    return 2\n",
        ("/src/pure_old.py", common_sha): b"same\n",
        ("/src/pure_new.py", src_sha): b"same\n",
        ("/assets/logo.bin", common_sha): b"\x89PNG\x00\x01",
        ("/assets/logo.bin", src_sha): b"\x89PNG\x00\x02",
        ("/lock/huge.yaml", common_sha): b"x" * 100,
        ("/lock/huge.yaml", src_sha): b"y" * 600,
    }

    def _handler(
        method: str, path: str, headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("x-tfs-fedauthredirect") == "Suppress"
        parsed = urlsplit(path)
        qs = parse_qs(parsed.query)
        pr_base = "/My%20Proj/_apis/git/repositories/App/pullRequests"
        repo_base = "/My%20Proj/_apis/git/repositories/App"

        if method == "GET" and parsed.path == f"{pr_base}/77/iterations":
            # Deliberately unsorted + omit commonRefCommit on latest iteration to verify diffs/commits fallback.
            return _json_resp(200, {"value": [
                {"id": 3, "sourceRefCommit": {"commitId": src_sha}, "targetRefCommit": {"commitId": tgt_sha}},
                {"id": 1, "sourceRefCommit": {"commitId": "0" * 40}, "targetRefCommit": {"commitId": tgt_sha}},
            ]})
        if method == "GET" and parsed.path == f"{repo_base}/diffs/commits":
            assert qs.get("baseVersion") == [tgt_sha]
            assert qs.get("targetVersion") == [src_sha]
            assert qs.get("diffCommonCommit") == ["true"]
            return _json_resp(200, {"commonCommit": common_sha})
        if method == "GET" and parsed.path == f"{pr_base}/77/iterations/3/changes":
            return _json_resp(200, {"changeEntries": [
                {"changeType": "edit", "item": {"path": "/src", "gitObjectType": "tree", "isFolder": True}},
                {"changeType": "edit", "item": {"path": "/src/edit.py"}},
                {"changeType": "add", "item": {"path": "/src/added.py"}},
                {"changeType": "delete", "originalPath": "/src/removed.py", "item": {"path": None}},
                {"changeType": "edit, rename", "originalPath": "/src/old_name.py", "item": {"path": "/src/new_name.py"}},
                {"changeType": "delete, sourceRename", "originalPath": "/src/old_name.py", "item": {"path": None}},
                {"changeType": "rename", "originalPath": "/src/pure_old.py", "item": {"path": "/src/pure_new.py"}},
                {"changeType": "edit", "item": {"path": "/assets/logo.bin"}},
                {"changeType": "edit", "item": {"path": "/lock/huge.yaml"}},
            ]})
        if method == "GET" and parsed.path == f"{repo_base}/items":
            assert headers.get("accept") == "application/octet-stream"
            item_path = (qs.get("path") or [""])[0]
            ver = (qs.get("versionDescriptor.version") or [""])[0]
            if item_path == "/src":
                return _json_resp(200, {"gitObjectType": "tree", "isFolder": True, "path": "/src"})
            raw = blobs.get((item_path, ver))
            if raw is None:
                return _json_resp(404, {"message": "not found"})
            return _blob_resp(raw)
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="My Proj/App", protocol="azure-devops", perspective="reviewer",
            api_base=srv.base_url, source="master",
        )
        tok = ResolvedToken(value="ado-tok", auth_kind="bearer")
        drv = AzureDevOpsProtocolDriver()

        res = fetch_ado_diff(drv, "My Proj/App", 77, max_file_bytes=512, config=cfg, token=tok)
        assert res["supported"] is True
        assert res["iteration_id"] == 3
        assert res["source_sha"] == src_sha
        assert res["target_sha"] == tgt_sha
        assert res["common_commit"] == common_sha
        assert res["truncated"] is False

        # Folder skipped; deleted file with item.path=None preserved; rename preserves original_path.
        paths = [c["path"] for c in res["changed_files"]]
        assert "/src" not in paths
        assert "/src/removed.py" in paths
        rename_rec = next(c for c in res["changed_files"] if c["path"] == "/src/new_name.py")
        assert rename_rec["original_path"] == "/src/old_name.py"

        diff_text = res["diff"]
        assert "diff --git a/src/edit.py b/src/edit.py" in diff_text
        assert "-old\n+new\n" in diff_text
        assert "\\ No newline at end of file" in diff_text
        assert "--- /dev/null\n+++ b/src/added.py" in diff_text and "+hello\n+world\n" in diff_text
        assert "new file mode 100644" not in diff_text
        assert "--- a/src/removed.py\n+++ /dev/null" in diff_text and "-bye\n" in diff_text
        assert "deleted file mode 100644" not in diff_text
        assert "rename from src/old_name.py\nrename to src/new_name.py" in diff_text
        # Split sourceRename entry was deduplicated (no bogus deleted file mode for old_name.py).
        assert "diff --git a/src/old_name.py b/src/old_name.py" not in diff_text
        assert "similarity index 100%\nrename from src/pure_old.py\nrename to src/pure_new.py" in diff_text
        assert "Binary files a/assets/logo.bin and b/assets/logo.bin differ" in diff_text

        omitted = {(o["path"], o["reason"]) for o in res["omitted_files"]}
        assert ("/assets/logo.bin", "binary") in omitted
        assert ("/lock/huge.yaml", "file_too_large") in omitted

        # --path filter narrows changed_files and diff (matching original_path too) and applies max_files after filter.
        filtered = fetch_ado_diff(
            drv, "My Proj/App", 77, paths=("src/old_name.py",), max_files=1, config=cfg, token=tok,
        )
        assert [c["path"] for c in filtered["changed_files"]] == ["/src/new_name.py", "/src/old_name.py"]
        assert "rename from src/old_name.py" in filtered["diff"]
        assert "src/edit.py" not in filtered["diff"]
        assert filtered["truncated"] is False

        # max_files cap records remaining files and sets truncated=True.
        capped = fetch_ado_diff(drv, "My Proj/App", 77, max_files=1, config=cfg, token=tok)
        assert capped["truncated"] is True
        assert any(o["reason"] == "max_files_exceeded" for o in capped["omitted_files"])

        # max_total_bytes cap stops cleanly without duplicating omission entries.
        tight = fetch_ado_diff(drv, "My Proj/App", 77, max_total_bytes=40, config=cfg, token=tok)
        assert tight["truncated"] is True
        assert any(o["reason"] == "diff_budget_exceeded" for o in tight["omitted_files"])
        omitted_paths = [o["path"] for o in tight["omitted_files"]]
        assert len(omitted_paths) == len(set(omitted_paths))

        # ADO get_file: head, base (common_commit), explicit SHA without PR number, line slice, binary, oversize, dir, 404.
        f_head = drv.get_file(
            "My Proj/App", 77, "/src/added.py", ref="head", start_line=2, end_line=2, config=cfg, token=tok,
        )
        assert f_head["commit_sha"] == src_sha and f_head["content"] == "world\n"
        assert f_head["total_lines"] == 2 and f_head["start_line"] == 2 and f_head["end_line"] == 2
        assert f_head["truncated"] is True and f_head["binary"] is False

        f_base = drv.get_file("My Proj/App", 77, "src/removed.py", ref="base", config=cfg, token=tok)
        assert f_base["commit_sha"] == common_sha and f_base["content"] == "bye\n"

        f_sha = drv.get_file("My Proj/App", None, "src/edit.py", ref=src_sha, config=cfg, token=tok)
        assert f_sha["number"] is None and f_sha["commit_sha"] == src_sha and "new" in f_sha["content"]

        f_bin = drv.get_file("My Proj/App", 77, "assets/logo.bin", ref="head", config=cfg, token=tok)
        assert f_bin["binary"] is True and f_bin["content"] == "" and f_bin["size_bytes"] == 6

        with pytest.raises(ProtocolError, match="exceeds 512-byte limit"):
            drv.get_file("My Proj/App", 77, "lock/huge.yaml", ref="head", max_bytes=512, config=cfg, token=tok)
        with pytest.raises(ProtocolError, match="directory"):
            drv.get_file("My Proj/App", 77, "src", ref="head", config=cfg, token=tok)
        with pytest.raises(ProtocolError, match="not found"):
            drv.get_file("My Proj/App", 77, "src/missing.py", ref="head", config=cfg, token=tok)
    finally:
        srv.close()


def test_ado_blob_signin_page_fails_closed() -> None:
    src_sha = "4" * 40
    common_sha = "5" * 40

    def _handler(
        _m: str, path: str, _h: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if "/iterations?" in path:
            return _json_resp(200, {"value": [{
                "id": 1,
                "sourceRefCommit": {"commitId": src_sha},
                "targetRefCommit": {"commitId": common_sha},
                "commonRefCommit": {"commitId": common_sha},
            }]})
        if "/iterations/1/changes?" in path:
            return _json_resp(200, {"changeEntries": [{"changeType": "add", "item": {"path": "/a.py"}}]})
        if "/items?" in path:
            return 203, {"Content-Type": "text/html"}, b"<html>Sign in</html>"
        return _json_resp(404, {})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="reviewer",
            api_base=srv.base_url, source="master",
        )
        tok = ResolvedToken(value="expired", auth_kind="bearer")
        drv = AzureDevOpsProtocolDriver()
        with pytest.raises(ProtocolError, match="sign-in page"):
            drv.get_diff("Proj/Repo", 1, config=cfg, token=tok)
        with pytest.raises(ProtocolError, match="sign-in page"):
            drv.get_file("Proj/Repo", 1, "a.py", ref="head", config=cfg, token=tok)
    finally:
        srv.close()


def test_github_and_gitea_file_reads_and_diff_path_filtering() -> None:
    head_sha = "a" * 40
    base_sha = "b" * 40
    mb_sha = "c" * 40

    def _gh_handler(
        _m: str, path: str, headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/v3/repos/octo/demo/pulls/9":
            if headers.get("accept") == "application/vnd.github.v3.diff":
                diff = (
                    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-1\n+2\n"
                    "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-3\n+4\n"
                )
                return 200, {"Content-Type": "text/plain"}, diff.encode("utf-8")
            return _json_resp(200, {"head": {"sha": head_sha}, "base": {"sha": base_sha}})
        if parsed.path == f"/api/v3/repos/octo/demo/compare/{base_sha}...{head_sha}":
            return _json_resp(200, {"merge_base_commit": {"sha": mb_sha}})
        if parsed.path == "/api/v3/repos/octo/demo/contents/src/a.py":
            assert headers.get("accept") == "application/vnd.github.raw+json"
            ref = (qs.get("ref") or [""])[0]
            return _blob_resp(f"content@{ref[:6]}\nline2\n".encode("utf-8"))
        if parsed.path == "/api/v3/repos/octo/demo/contents/src":
            return _json_resp(200, [{"type": "file", "path": "src/a.py", "sha": "1" * 40}])
        return _json_resp(404, {"message": "Not Found"})

    gh_srv = _LoopbackServer(_gh_handler)
    try:
        gh_cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{gh_srv.base_url}/api/v3",
        )
        gh_tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        gh = GitHubProtocolDriver()

        d = gh.get_diff("octo/demo", 9, paths=("b.py",), config=gh_cfg, token=gh_tok)
        assert "b.py" in d["diff"] and "a.py" not in d["diff"]
        assert d["path_filter"] == ["b.py"]

        f_mb = gh.get_file("octo/demo", 9, "src/a.py", ref="base", start_line=1, end_line=1, config=gh_cfg, token=gh_tok)
        assert f_mb["commit_sha"] == mb_sha and f_mb["content"] == f"content@{mb_sha[:6]}\n"
        assert f_mb["truncated"] is True

        f_tgt = gh.get_file("octo/demo", 9, "src/a.py", ref="target", config=gh_cfg, token=gh_tok)
        assert f_tgt["commit_sha"] == base_sha

        with pytest.raises(ProtocolError, match="directory"):
            gh.get_file("octo/demo", 9, "src", ref="head", config=gh_cfg, token=gh_tok)
    finally:
        gh_srv.close()

    def _gt_handler(
        _m: str, path: str, _h: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/v1/repos/org/app/pulls/4.diff":
            diff = (
                "diff --git a/one.go b/one.go\n--- a/one.go\n+++ b/one.go\n@@ -1 +1 @@\n-a\n+b\n"
                "diff --git a/two.go b/two.go\n--- a/two.go\n+++ b/two.go\n@@ -1 +1 @@\n-c\n+d\n"
            )
            return 200, {"Content-Type": "text/plain"}, diff.encode("utf-8")
        if parsed.path == "/api/v1/repos/org/app/pulls/4":
            return _json_resp(200, {
                "head": {"sha": head_sha}, "base": {"sha": base_sha}, "merge_base": mb_sha,
            })
        if parsed.path == "/api/v1/repos/org/app/raw/pkg/one.go":
            ref = (qs.get("ref") or [""])[0]
            return _blob_resp(f"package pkg // {ref[:6]}\n".encode("utf-8"))
        return _json_resp(404, {"message": "not found"})

    gt_srv = _LoopbackServer(_gt_handler)
    try:
        gt_cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url,
        )
        gt_tok = ResolvedToken(value="gt-tok", auth_kind="token")
        gt = GiteaProtocolDriver()

        gd = gt.get_diff("org/app", 4, paths=("two.go",), config=gt_cfg, token=gt_tok)
        assert "two.go" in gd["diff"] and "one.go" not in gd["diff"]

        gf = gt.get_file("org/app", 4, "pkg/one.go", ref="base", config=gt_cfg, token=gt_tok)
        assert gf["commit_sha"] == mb_sha and f"// {mb_sha[:6]}" in gf["content"]
    finally:
        gt_srv.close()


def test_standalone_cli_diff_path_and_file_verb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _StubDriver:
        protocol = "azure-devops"

        def get_diff(
            self, repo: str, number: int, *, paths: tuple[str, ...] = (),
            config: Any, token: Any = None,
        ) -> dict[str, Any]:
            calls.append(("get_diff", {"repo": repo, "number": number, "paths": paths}))
            return {
                "repo": repo, "number": number, "provider": config.protocol,
                "supported": True, "diff": "+matched\n", "path_filter": list(paths),
            }

        def get_file(
            self, repo: str, number: int | None, path: str, *, ref: str = "head",
            start_line: int | None = None, end_line: int | None = None,
            max_bytes: int = 262_144, config: Any, token: Any = None,
        ) -> dict[str, Any]:
            calls.append(("get_file", {
                "repo": repo, "number": number, "path": path, "ref": ref,
                "start_line": start_line, "end_line": end_line, "max_bytes": max_bytes,
            }))
            if path == "bin.dat":
                return {
                    "repo": repo, "number": number, "provider": config.protocol,
                    "path": path, "ref": ref, "commit_sha": "f" * 40, "size_bytes": 4,
                    "total_lines": 0, "start_line": None, "end_line": None,
                    "truncated": False, "binary": True, "content": "",
                }
            return {
                "repo": repo, "number": number, "provider": config.protocol,
                "path": path, "ref": ref, "commit_sha": "e" * 40, "size_bytes": 12,
                "total_lines": 2, "start_line": start_line or 1, "end_line": end_line or 2,
                "truncated": False, "binary": False, "content": "alpha\nbeta\n",
            }

    state_root = tmp_path / "apr-state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_DIR", str(state_root))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-home"))
    monkeypatch.setattr("agent_pull_requests.standalone_cli.get_protocol_driver", lambda _p: _StubDriver())
    monkeypatch.setattr("agent_pull_requests.standalone_inspect.enroll_for_read", lambda *a, **kw: None)

    # 1. diff --path threads normalized paths to driver:
    assert cli.main([
        "diff", "--repo", "Proj/App", "--number", "8",
        "--path", "/src/a.py", "--path", "src/b.py",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo", "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["path_filter"] == ["src/a.py", "src/b.py"]
    assert calls[-1] == ("get_diff", {"repo": "Proj/App", "number": 8, "paths": ("src/a.py", "src/b.py")})

    # 2. diff --path with --worktrees-command refuses cleanly (exit 2):
    assert cli.main([
        "diff", "--repo", "Proj/App", "--number", "8",
        "--path", "src/a.py", "--worktrees-command", "agent-worktrees", "--json",
    ]) == 2
    assert "--path" in json.loads(capsys.readouterr().out)["error"]

    # 3. file --json with --ref base and line slice:
    assert cli.main([
        "file", "--repo", "Proj/App", "--number", "8",
        "--path", "/src/a.py", "--ref", "base", "--start-line", "1", "--end-line", "1",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo", "--json",
    ]) == 0
    fout = json.loads(capsys.readouterr().out)
    assert fout["content"] == "alpha\nbeta\n"
    assert calls[-1][1]["ref"] == "base" and calls[-1][1]["start_line"] == 1

    # 4. file with explicit 40-char commit SHA works without --number (plain text output):
    sha = "d" * 40
    assert cli.main([
        "file", "--repo", "Proj/App", "--path", "src/a.py", "--ref", sha,
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo",
    ]) == 0
    assert capsys.readouterr().out == "alpha\nbeta\n"
    assert calls[-1][1]["number"] is None and calls[-1][1]["ref"] == sha

    # 5. Binary file exits 1 in plain-text mode, 0 in --json mode:
    assert cli.main([
        "file", "--repo", "Proj/App", "--number", "8", "--path", "bin.dat",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo",
    ]) == 1
    assert "binary" in capsys.readouterr().err

    # 6. Traversal path and invalid ref exit 2:
    assert cli.main([
        "file", "--repo", "Proj/App", "--number", "8", "--path", "../etc/passwd", "--json",
    ]) == 2
    capsys.readouterr()
    assert cli.main([
        "file", "--repo", "Proj/App", "--number", "8", "--path", "src/a.py", "--ref", "main", "--json",
    ]) == 2
    capsys.readouterr()


def test_review_round1_fixes_merge_base_fail_closed_quoted_renames_attempt_cap_and_text_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression coverage for Copilot review findings on PR #17134."""
    # 1. Quoted pure renames and C-quoted octal UTF-8 paths match --path filter cleanly.
    quoted_diff = (
        'diff --git "a/docs/old file.md" "b/docs/caf\\303\\251.md"\n'
        'similarity index 100%\n'
        'rename from "docs/old file.md"\n'
        'rename to "docs/caf\\303\\251.md"\n'
        'diff --git a/plain name.py "b/src/r\\303\\251sum\\303\\251.py"\n'
        'similarity index 100%\n'
        'rename from plain name.py\n'
        'rename to "src/r\\303\\251sum\\303\\251.py"\n'
    )
    f_cafe = filter_unified_diff_by_paths(quoted_diff, ("docs/café.md",))
    assert 'rename to "docs/caf\\303\\251.md"' in f_cafe and "plain name.py" not in f_cafe
    f_old = filter_unified_diff_by_paths(quoted_diff, ("docs/old file.md",))
    assert 'rename from "docs/old file.md"' in f_old
    f_mixed = filter_unified_diff_by_paths(quoted_diff, ("src/résumé.py",))
    assert "plain name.py" in f_mixed and "old file.md" not in f_mixed

    # 2. ADO: missing exact merge base never substitutes target tip; attempted unavailable/oversized blobs count toward max_files.
    src_sha = "1" * 40
    tgt_sha = "2" * 40
    item_calls = 0

    def _ado_no_mb_handler(
        _m: str, path: str, _h: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal item_calls
        parsed = urlsplit(path)
        if parsed.path.endswith("/iterations"):
            return _json_resp(200, {"value": [{
                "id": 1, "sourceRefCommit": {"commitId": src_sha}, "targetRefCommit": {"commitId": tgt_sha},
            }]})
        if parsed.path.endswith("/diffs/commits"):
            return _json_resp(404, {"message": "no common commit"})
        if parsed.path.endswith("/iterations/1/changes"):
            return _json_resp(200, {"changeEntries": [
                {"changeType": "edit", "item": {"path": "/edited.py"}},
                {"changeType": "add", "item": {"path": "/big1.bin"}},
                {"changeType": "add", "item": {"path": "/big2.bin"}},
                {"changeType": "add", "item": {"path": "/big3.bin"}},
            ]})
        if parsed.path.endswith("/items"):
            item_calls += 1
            return _blob_resp(b"z" * 1024)
        return _json_resp(404, {})

    ado_srv = _LoopbackServer(_ado_no_mb_handler)
    try:
        ado_cfg = ResolvedRepoConfig(
            repo="Proj/App", protocol="azure-devops", perspective="reviewer",
            api_base=ado_srv.base_url, source="master",
        )
        ado_tok = ResolvedToken(value="tok", auth_kind="bearer")
        ado = AzureDevOpsProtocolDriver()

        # get_diff omits edited file with missing_commit_sha instead of diffing against target tip,
        # and max_files=2 stops after 2 attempted blob fetches (big1, big2) instead of fetching big3.
        d = fetch_ado_diff(ado, "Proj/App", 5, max_file_bytes=256, max_files=2, config=ado_cfg, token=ado_tok)
        assert d["common_commit"] == ""
        assert d["truncated"] is True
        omitted = {(o["path"], o["reason"]) for o in d["omitted_files"]}
        assert ("/edited.py", "missing_commit_sha") in omitted
        assert ("/big1.bin", "file_too_large") in omitted
        assert ("/big2.bin", "file_too_large") in omitted
        assert ("/big3.bin", "max_files_exceeded") in omitted
        assert item_calls == 2

        # get_file --ref base fails closed instead of substituting target_sha:
        with pytest.raises(ProtocolError, match="exact merge base is unavailable"):
            ado.get_file("Proj/App", 5, "edited.py", ref="base", config=ado_cfg, token=ado_tok)
    finally:
        ado_srv.close()

    # 3. GitHub & Gitea: missing exact merge base fails closed on --ref base instead of substituting target tip.
    def _gh_no_mb(_m: str, path: str, _h: dict[str, str], _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if "/pulls/9" in path:
            return _json_resp(200, {"head": {"sha": src_sha}, "base": {"sha": tgt_sha}})
        if "/compare/" in path:
            return _json_resp(404, {"message": "Not Found"})
        return _json_resp(404, {})

    gh_srv = _LoopbackServer(_gh_no_mb)
    try:
        gh_cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{gh_srv.base_url}/api/v3",
        )
        with pytest.raises(ProtocolError, match="exact merge base is unavailable"):
            GitHubProtocolDriver().get_file(
                "octo/demo", 9, "a.py", ref="base", config=gh_cfg,
                token=ResolvedToken(value="t", auth_kind="bearer"),
            )
    finally:
        gh_srv.close()

    def _gt_no_mb(_m: str, path: str, _h: dict[str, str], _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if "/pulls/4" in path:
            return _json_resp(200, {"head": {"sha": src_sha}, "base": {"sha": tgt_sha}, "merge_base": ""})
        return _json_resp(404, {})

    gt_srv = _LoopbackServer(_gt_no_mb)
    try:
        gt_cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url,
        )
        with pytest.raises(ProtocolError, match="exact merge base is unavailable"):
            GiteaProtocolDriver().get_file(
                "org/app", 4, "a.py", ref="base", config=gt_cfg,
                token=ResolvedToken(value="t", auth_kind="token"),
            )
    finally:
        gt_srv.close()

    # 4. Plain-text `diff` warns on stderr when truncated or omitted_files is non-empty.
    class _PartialDiffDriver:
        protocol = "azure-devops"

        def get_diff(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "provider": config.protocol,
                "supported": True, "diff": "",
                "omitted_files": [{"path": "/big.yaml", "reason": "file_too_large"}],
                "truncated": True,
            }

    state_root = tmp_path / "apr-warn-state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_DIR", str(state_root))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-warn"))
    monkeypatch.setattr("agent_pull_requests.standalone_cli.get_protocol_driver", lambda _p: _PartialDiffDriver())
    monkeypatch.setattr("agent_pull_requests.standalone_inspect.enroll_for_read", lambda *a, **kw: None)
    assert cli.main([
        "diff", "--repo", "Proj/App", "--number", "11",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo",
    ]) == 0
    captured = capsys.readouterr()
    assert "warning: incomplete diff" in captured.err
    assert "1 file(s) omitted" in captured.err
    assert "diff truncated" in captured.err


def test_review_round2_fixes_lf_only_splitting_and_git_modes() -> None:
    """Regression coverage for Copilot Round 2 review findings on PR #17134."""
    from agent_pull_requests.protocol_azure_devops_diff import _synthesize_unified_diff
    from agent_pull_requests.protocol_file_helpers import build_file_payload

    # 1. File line slicing splits strictly on LF, ignoring Unicode U+2028 and bare CR.
    raw = "alpha\u2028new\rbare\n".encode("utf-8")
    f_all = build_file_payload(
        repo="o/r", number=1, provider="github", path="a.txt", ref="head",
        commit_sha="1" * 40, raw=raw,
    )
    assert f_all["total_lines"] == 1 and f_all["start_line"] == 1 and f_all["end_line"] == 1
    f_line2 = build_file_payload(
        repo="o/r", number=1, provider="github", path="a.txt", ref="head",
        commit_sha="1" * 40, raw=raw, start_line=2, end_line=2,
    )
    assert f_line2["content"] == "" and f_line2["start_line"] is None and f_line2["end_line"] is None

    # 2. Diff path filtering splits strictly on LF so embedded U+2028 + 'diff --git' never truncates a hunk.
    tricky_diff = (
        "diff --git a/real.txt b/real.txt\n"
        "--- a/real.txt\n"
        "+++ b/real.txt\n"
        "@@ -1 +1,2 @@\n"
        " keep\n"
        "+one\u2028diff --git a/other.txt b/other.txt\n"
        "diff --git a/other.txt b/other.txt\n"
        "--- a/other.txt\n"
        "+++ b/other.txt\n"
        "@@ -1 +1 @@\n"
        "-x\n"
        "+y\n"
    )
    kept = filter_unified_diff_by_paths(tricky_diff, ("real.txt",))
    assert "+one\u2028diff --git a/other.txt b/other.txt\n" in kept
    assert "-x\n+y\n" not in kept

    # 3. Synthesized ADO diff splits strictly on LF (correct @@ -1 +1 @@ and no spurious no-newline marker).
    hunk, omit = _synthesize_unified_diff(
        "u.txt", "u.txt", "alpha\u2028old\n".encode("utf-8"), "alpha\u2028new\n".encode("utf-8"),
        is_add=False, is_delete=False, is_rename=False,
    )
    assert omit is None
    assert "@@ -1 +1 @@\n" in hunk
    assert "\\ No newline at end of file" not in hunk

    # 4. Known Git modes are preserved (executable / symlink / mode-only edit); unknown mode-only edit reports omission.
    exec_add, _ = _synthesize_unified_diff(
        "run.sh", "run.sh", b"", b"#!/bin/sh\n",
        is_add=True, is_delete=False, is_rename=False, head_mode="100755",
    )
    assert "new file mode 100755\n" in exec_add
    sym_del, _ = _synthesize_unified_diff(
        "link", "link", b"target", b"",
        is_add=False, is_delete=True, is_rename=False, base_mode="120000",
    )
    assert "deleted file mode 120000\n" in sym_del
    mode_only_known, mode_omit_known = _synthesize_unified_diff(
        "run.sh", "run.sh", b"#!/bin/sh\n", b"#!/bin/sh\n",
        is_add=False, is_delete=False, is_rename=False, base_mode="100644", head_mode="100755",
    )
    assert mode_omit_known is None
    assert "old mode 100644\nnew mode 100755\n" in mode_only_known
    mode_only_unknown, mode_omit_unknown = _synthesize_unified_diff(
        "run.sh", "run.sh", b"#!/bin/sh\n", b"#!/bin/sh\n",
        is_add=False, is_delete=False, is_rename=False,
    )
    assert mode_only_unknown == "" and mode_omit_unknown == "mode_or_metadata_only"


def test_review_round3_fixes_bounded_diff_work_and_spaced_mode_only_path() -> None:
    """Regression coverage for Copilot Round 3 review findings on PR #17134."""
    import difflib

    from agent_pull_requests.protocol_azure_devops_diff import _synthesize_unified_diff

    # 1. Prefix/suffix trimming preserves exact hunk line numbers on large files with a small middle edit.
    base_lines = [f"line-{i}\n" for i in range(1, 51)]
    head_lines = list(base_lines)
    head_lines[25] = "line-26-edited\n"
    hunk, omit = _synthesize_unified_diff(
        "big.txt", "big.txt",
        "".join(base_lines).encode("utf-8"), "".join(head_lines).encode("utf-8"),
        is_add=False, is_delete=False, is_rename=False, max_line_work=500,
    )
    assert omit is None
    expected_body = "".join(
        difflib.unified_diff(base_lines, head_lines, fromfile="a/big.txt", tofile="b/big.txt", n=3)
    )
    assert hunk == f"diff --git a/big.txt b/big.txt\n{expected_body}"

    # 2. Pathological swapped unique lines exceeding max_line_work fail fast with diff_complexity_exceeded.
    swapped_base = [f"u{i}\n" for i in range(40)]
    swapped_head = [swapped_base[i ^ 1] for i in range(40)]
    hunk_complex, omit_complex = _synthesize_unified_diff(
        "swap.txt", "swap.txt",
        "".join(swapped_base).encode("utf-8"), "".join(swapped_head).encode("utf-8"),
        is_add=False, is_delete=False, is_rename=False, max_line_work=500,
    )
    assert hunk_complex == "" and omit_complex == "diff_complexity_exceeded"

    # 3. Mode-only diff for a spaced path containing ' b/' matches the exact path and not the prefix.
    spaced_mode_diff = (
        "diff --git a/docs/a b/c b/docs/a b/c\n"
        "old mode 100644\n"
        "new mode 100755\n"
    )
    assert filter_unified_diff_by_paths(spaced_mode_diff, ("docs/a b/c",)) == spaced_mode_diff
    assert filter_unified_diff_by_paths(spaced_mode_diff, ("docs/a",)) == ""



