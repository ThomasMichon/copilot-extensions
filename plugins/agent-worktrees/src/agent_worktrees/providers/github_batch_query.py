"""Source-owned GitHub query shape and bounded, non-secret variables."""

from __future__ import annotations

from dataclasses import dataclass
import re

API_BASE = "https://api.github.com"
ENDPOINT = API_BASE + "/graphql"
MAX_MEMBERS = 10
PAGE_SIZE = 100
# Ten members of labels, reviews, one status page and eight suites of fifty runs
# need 7,090 nodes and 130 connection requests: within 8,192 nodes and one point.
SUITE_PAGE_SIZE = 8
RUN_PAGE_SIZE = 50
MAX_RECORDS = 20_000
CHECK_IDENTITY = "commit-check-suites-latest/v1"
COLLECTIONS = ("labels", "reviews", "checks")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}")
_PAGE = "totalCount pageInfo { hasNextPage endCursor }"
_MEMBER = """
  pINDEX: pullRequest(number: $nINDEX) {
    number state merged mergeable headRefOid baseRefOid baseRefName updatedAt title isDraft
    author { login }
    labels(first: 100, after: $labelsINDEX) @include(if: $readLabelsINDEX) {
      PAGE nodes { id name }
    }
    reviews(first: 100, after: $reviewsINDEX) @include(if: $readReviewsINDEX) {
      PAGE nodes { id fullDatabaseId state submittedAt author { login } commit { oid } }
    }
    commits(last: 1) { nodes { commit { oid
      statusCheckRollup @include(if: $readStatusINDEX) {
        contexts(first: 100, after: $statusINDEX) {
          statusContextCount PAGE nodes {
            __typename ... on StatusContext { id context state description targetUrl createdAt }
          }
        }
      }
      checkSuites(first: $suitesINDEX, after: $checksINDEX) @include(if: $readChecksINDEX) {
        PAGE edges { cursor node { id
          checkRuns(first: RUN_PAGE, after: $runsINDEX, filterBy: { checkType: LATEST }) {
            PAGE nodes { id name status conclusion detailsUrl url summary title }
          }
        } }
      }
    } } }
  }
""".replace("RUN_PAGE", str(RUN_PAGE_SIZE)).replace("PAGE", _PAGE)


@dataclass(frozen=True)
class PageRequest:
    number: int
    labels: str | None | bool = None
    reviews: str | None | bool = None
    checks: str | None | bool = None
    runs: str | None = None
    status: str | None | bool = None


def _cursor(value: object) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 1024
        and value.isascii() and all(char.isprintable() for char in value)
    )


def validate_selection(repository: str, numbers: object, api_base: str = API_BASE) -> tuple[int, ...]:
    if (
        api_base != API_BASE or not isinstance(repository, str)
        or _REPOSITORY.fullmatch(repository) is None
        or repository.split("/")[1] in (".", "..")
        or not isinstance(numbers, (tuple, list)) or not 1 <= len(numbers) <= MAX_MEMBERS
        or any(type(number) is not int or not 1 <= number <= 2_147_483_647 for number in numbers)
        or len(set(numbers)) != len(numbers)
    ):
        raise ValueError("snapshot batch requires 1..10 distinct GitHub.com PRs in one repository")
    return tuple(numbers)


def query(repository: str, requests: tuple[PageRequest, ...]) -> dict[str, object]:
    """Only member cardinality changes source text; all caller data is variables."""
    validate_selection(repository, [request.number for request in requests])
    owner, name = repository.split("/")
    declarations = ["$owner: String!", "$name: String!"]
    variables: dict[str, object] = {"owner": owner, "name": name}
    selections = []
    for index, request in enumerate(requests):
        declarations.append(f"$n{index}: Int!")
        variables[f"n{index}"] = request.number
        for collection in COLLECTIONS:
            cursor = getattr(request, collection)
            if cursor is not None and cursor is not False and not _cursor(cursor):
                raise ValueError("invalid snapshot batch collection cursor")
            flag = "read" + collection.title() + str(index)
            declarations.extend([f"${collection}{index}: String", f"${flag}: Boolean!"])
            variables[collection + str(index)] = cursor if isinstance(cursor, str) else None
            variables[flag] = cursor is not False
        if request.runs is not None and (request.checks is False or not _cursor(request.runs)) or (
            request.status is not None and request.status is not False and not _cursor(request.status)
        ):
            raise ValueError("invalid snapshot batch collection cursor")
        # A run continuation re-reads exactly the one suite after its preceding cursor.
        declarations.extend([
            f"$suites{index}: Int!", f"$runs{index}: String",
            f"$status{index}: String", f"$readStatus{index}: Boolean!",
        ])
        variables[f"suites{index}"] = 1 if request.runs is not None else SUITE_PAGE_SIZE
        variables[f"runs{index}"] = request.runs
        variables[f"status{index}"] = request.status if isinstance(request.status, str) else None
        variables[f"readStatus{index}"] = request.status is not False
        selections.append(_MEMBER.replace("INDEX", str(index)))
    document = (
        "query PRSnapshotBatch(" + ", ".join(declarations) + ") {\n"
        "rateLimit { cost remaining resetAt }\n"
        "repository(owner: $owner, name: $name) { nameWithOwner\n"
        + "".join(selections) + "\n} }"
    )
    return {"query": document, "variables": variables}


def contract() -> dict[str, object]:
    return {
        "protocol": "agent-worktrees.pr-snapshot-batch/v1",
        "command": ["pr-watch", "snapshot-batch"], "providers": ["github"],
        "api_bases": [API_BASE], "credential": "observe/per-request",
        "source_config_api_bases": ["https://github.com", API_BASE],
        "max_members": MAX_MEMBERS, "page_size": PAGE_SIZE,
        "check_identity": CHECK_IDENTITY, "suite_page_size": SUITE_PAGE_SIZE,
        "run_page_size": RUN_PAGE_SIZE,
        "max_query_nodes": 8192, "expected_query_cost": 1,
        "max_requests": 64, "capture_bytes": 1_048_576,
        "requires": ["curl"], "requires_binary_qualification": True,
        "effects": "query-only", "scalar_default": "unchanged",
        "caller_backoff_persistence_required": True,
    }
