"""Complete provider enumeration without enabling bulk completion."""

import json
import subprocess

import pytest

from agent_worktrees.providers import gitea, repository_inventory as inventory
from agent_worktrees.providers.base import ProviderError
from agent_worktrees.providers.gitea import GiteaProvider
from agent_worktrees.providers.github import GitHubProvider


def row(number=1, **changes):
    return {
        "number": number, "url": f"https://github.com/example/widgets/pull/{number}",
        "state": "open", "title": f"Change {number}", "created_at": "2026-01-01T00:00:00Z",
        "author": "author-a", "head_sha": "a" * 40, "base_repo": "example/widgets", **changes,
    }


def response(rows, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(rows), "later page unavailable" if code else "")


def test_complete_listing_reads_beyond_one_full_page(monkeypatch):
    calls = []

    def run(argv, *, env):
        calls.append((argv, env))
        pages = json.dumps([row(n) for n in range(1, 101)]) + "\n" + json.dumps([row(101)])
        return subprocess.CompletedProcess(argv, 0, pages, "")

    monkeypatch.setattr(inventory, "run_cli", run)
    result = GitHubProvider().list_open_pull_records("example/widgets", token="scoped-token")
    assert len(result) == 101
    assert len(calls) == 1 and "--paginate" in calls[0][0]
    assert all(env["GH_TOKEN"] == "scoped-token" for _, env in calls)
    assert all("--hostname" in argv and "github.com" in argv for argv, _ in calls)
    assert result[-1]["number"] == 101 and "base_repo" not in result[-1]


def test_later_page_failure_never_returns_partial_success(monkeypatch):
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k: response([row(n) for n in range(1, 101)], 1))
    with pytest.raises(ProviderError, match="did not complete"):
        GitHubProvider().list_open_pull_records("example/widgets")


@pytest.mark.parametrize("payload", [
    {}, [None], [row(number=True)], [row(state="closed")], [row(author=42)],
    [row(base_repo="example/other")], [row(url="https://foreign.example/example/widgets/pull/1")],
    [row(url="https://github.com/example/other/pull/1")],
    [row(created_at="not-time")], [row(created_at="2026-01-01T00:00:00")],
])
def test_malformed_or_foreign_provider_data_refuses(monkeypatch, payload):
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k: response(payload))
    with pytest.raises(ProviderError):
        GitHubProvider().list_open_pull_records("example/widgets")


def test_repeated_page_is_incomplete_not_a_false_total(monkeypatch):
    pages = json.dumps([row(1)]) + "\n" + json.dumps([row(1)])
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k:
                        subprocess.CompletedProcess([], 0, pages, ""))
    with pytest.raises(ProviderError, match="repeated"):
        GitHubProvider().list_open_pull_records("example/widgets")


def test_short_nonterminal_page_still_reads_native_pager_output(monkeypatch):
    pages = json.dumps([row(1)]) + "\n" + json.dumps([row(2)])
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k:
                        subprocess.CompletedProcess([], 0, pages, ""))
    assert len(GitHubProvider().list_open_pull_records("example/widgets")) == 2


def test_truncated_pager_stream_cannot_be_complete(monkeypatch):
    pages = json.dumps([row(1)]) + "\n["
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k:
                        subprocess.CompletedProcess([], 0, pages, ""))
    with pytest.raises(ProviderError, match="page 2"):
        GitHubProvider().list_open_pull_records("example/widgets")


def test_empty_provider_inventory_is_valid(monkeypatch):
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k: response([]))
    assert GitHubProvider().list_open_pull_records("example/widgets") == ()


def test_nullable_metadata_does_not_erase_a_known_open_pr(monkeypatch):
    monkeypatch.setattr(inventory, "run_cli", lambda *_a, **_k:
                        response([row(author=None, head_sha=None, title=None)]))
    result = GitHubProvider().list_open_pull_records("example/widgets")
    assert result[0]["number"] == 1 and result[0]["author"] is None
    assert set(result[0]["metadata_unknown"]) == {"title", "author", "head_sha"}


def test_wrong_ambient_identity_never_reaches_repository_read(monkeypatch):
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "another-account\n", "")

    monkeypatch.setattr(inventory, "run_cli", run)
    with pytest.raises(ProviderError, match="identity"):
        GitHubProvider().list_open_pull_records("example/widgets", expected_login="expected-account")
    assert len(calls) == 1 and calls[0][-3] == "https://api.github.com/user"


def test_explicit_provider_host_is_pinned_to_absolute_endpoint(monkeypatch):
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return response([])

    monkeypatch.setattr(inventory, "run_cli", run)
    GitHubProvider().list_open_pull_records("example/widgets", api_base="https://forge.example/api/v3")
    assert calls[0][4].startswith("https://forge.example/api/v3/repos/example/widgets/")


@pytest.mark.parametrize("actual", ["expected-account", "another-account"])
def test_enterprise_token_aliases_and_explicit_identity_are_enforced(monkeypatch, actual):
    calls = []
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.setenv(key, "unrelated-inherited-token")

    def run(argv, *, env):
        calls.append((argv, env))
        if argv[-1] == ".login":
            return subprocess.CompletedProcess(argv, 0, actual, "")
        return response([])

    monkeypatch.setattr(inventory, "run_cli", run)
    read = lambda: GitHubProvider().list_open_pull_records(
        "example/widgets", api_base="https://forge.example/api/v3",
        token="selected-repository-token", expected_login="expected-account",
    )
    if actual == "expected-account":
        assert read() == () and len(calls) == 2
    else:
        with pytest.raises(ProviderError, match="identity"):
            read()
        assert len(calls) == 1
    assert all(
        env[key] == "selected-repository-token"
        for _, env in calls
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    )


def test_read_only_inventory_does_not_unlock_existing_bulk_merge():
    with pytest.raises(ProviderError, match="gitea-only"):
        GitHubProvider().list_open_pulls("example/widgets")


# ── Gitea repository PR inventory (#16633) ───────────────────────────────────

GITEA_BASE = "https://gitea.example.test"


def gitea_row(number=1, *, base_url=GITEA_BASE, repo="example/widgets", **changes):
    return {
        "number": number,
        "html_url": f"{base_url}/{repo}/pulls/{number}",
        "state": "open",
        "merged": False,
        "title": f"Change {number}",
        "created_at": "2026-01-01T00:00:00Z",
        "user": {"login": "author-a"},
        "head": {"sha": "a" * 40, "ref": f"pr/change-{number}"},
        "base": {"ref": "dev", "sha": "b" * 40, "repo": {"full_name": repo}},
        "body": "",
        **changes,
    }


def _mock_gitea_pages(monkeypatch, pages, *, base_url=GITEA_BASE):
    calls = []

    def invoke(argv, **_options):
        url = next(part for part in argv if part.startswith("http"))
        calls.append(url)
        page = int(url.split("page=")[1].split("&")[0])
        selected = pages[page - 1]
        status, rows, count = selected
        body = rows if isinstance(rows, str) else json.dumps(rows)
        footer = argv[argv.index("-w") + 1]
        if "%header{x-total-count}" in footer:
            count_text = "" if count is None else str(count)
            footer = footer.replace("%header{x-total-count}", count_text)
        footer = footer.replace("%{http_code}", str(status))
        return subprocess.CompletedProcess(argv, 0, body + footer, "")

    monkeypatch.setattr(gitea, "run_cli", invoke)
    return calls


def test_gitea_inventory_paginates_with_total_count_and_parses_attribution(monkeypatch):
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [
            gitea_row(1, body="Details\n<!-- agent-worktrees:source codename=mint-otter-1a2b -->\n"),
            gitea_row(2),
        ], 3),
        (200, [gitea_row(3)], 3),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert [r["number"] for r in result] == [1, 2, 3]
    assert len(calls) == 2  # stops once X-Total-Count is satisfied
    assert result[0]["source_attribution"] == {"codename": "mint-otter-1a2b", "has_enc": False}
    assert result[0]["author"] == "author-a"
    assert result[0]["head_ref"] == "pr/change-1"
    assert result[0]["base_ref"] == "dev"
    assert result[0]["metadata_unknown"] == []


def test_gitea_inventory_handles_clamped_pages_without_total_count(monkeypatch):
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [gitea_row(1)], None),
        (200, [gitea_row(2)], None),
        (200, [], None),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert [r["number"] for r in result] == [1, 2]
    assert len(calls) == 3


def test_gitea_inventory_supports_path_prefixed_api_base(monkeypatch):
    prefixed = "https://gitea.example.test/gitea"
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [gitea_row(5, base_url=prefixed)], 1),
    ], base_url=prefixed)
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=prefixed, token="tok",
    )
    assert len(result) == 1 and result[0]["url"] == f"{prefixed}/example/widgets/pulls/5"
    assert calls[0].startswith(f"{prefixed}/api/v1/repos/example/widgets/pulls?")


def test_gitea_inventory_empty_is_valid(monkeypatch):
    _mock_gitea_pages(monkeypatch, [(200, [], 0)])
    assert GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    ) == ()


def test_gitea_inventory_preserves_nullable_metadata(monkeypatch):
    _mock_gitea_pages(monkeypatch, [
        (200, [gitea_row(1, title=None, user=None, head={"sha": None, "ref": "pr/x"})], 1),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert result[0]["author"] is None and result[0]["title"] is None and result[0]["head_sha"] is None
    assert set(result[0]["metadata_unknown"]) == {"title", "author", "head_sha"}


def test_gitea_inventory_requires_token_and_api_base():
    with pytest.raises(ProviderError, match="token"):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token=None)
    with pytest.raises(ProviderError, match="api_base"):
        GiteaProvider().list_open_pull_records("example/widgets", api_base="", token="tok")


def test_gitea_inventory_later_page_error_fails_closed(monkeypatch):
    monkeypatch.setattr(gitea.time, "sleep", lambda _s: None)
    _mock_gitea_pages(monkeypatch, [
        (200, [gitea_row(1)], 2),
        (500, "boom", 2),
    ])
    with pytest.raises(ProviderError, match="HTTP 500") as ei:
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")
    assert ei.value.transient is True


@pytest.mark.parametrize("pages", [
    [(200, [gitea_row(1)], 2), (200, [gitea_row(2)], 3)],      # changed total count
    [(200, [gitea_row(1)], 2), (200, [], 2)],                  # ended early
    [(200, [gitea_row(1), gitea_row(2)], 1)],                  # count contradicts rows
    [(200, [gitea_row(1)], 2), (200, [gitea_row(1)], 2)],      # repeated PR
])
def test_gitea_inventory_count_mismatch_or_duplicate_refuses(monkeypatch, pages):
    _mock_gitea_pages(monkeypatch, pages)
    with pytest.raises(ProviderError):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")


@pytest.mark.parametrize("payload", [
    {},
    [None],
    [gitea_row(number=True)],
    [gitea_row(state="closed")],
    [gitea_row(merged=True)],
    [gitea_row(html_url="https://foreign.example/example/widgets/pulls/1")],
    [gitea_row(html_url=f"{GITEA_BASE}/example/other/pulls/1")],
    [gitea_row(base={"ref": "dev", "sha": "b" * 40, "repo": {"full_name": "example/other"}})],
    [gitea_row(created_at="not-time")],
    [gitea_row(created_at="2026-01-01T00:00:00")],
])
def test_gitea_inventory_rejects_malformed_or_foreign_rows(monkeypatch, payload):
    _mock_gitea_pages(monkeypatch, [(200, payload, 1)])
    with pytest.raises(ProviderError):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")

