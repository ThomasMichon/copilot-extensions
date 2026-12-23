"""GitHub query shapes and repository-slug syntax used by the CLI."""

from __future__ import annotations

import argparse
import re

PR_URL_NUMBER_RE = re.compile(r"/pull/(\d+)\s*$")

STATUS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "number title url state isDraft mergeable reviewDecision "
    "} } }"
)

WATCH_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "state merged mergeable reviewDecision headRefOid updatedAt "
    "reviews(last: 100) { nodes { id state submittedAt author { login } commit { oid } } } "
    "commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } "
    "} } }"
)

RICH_STATUS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "id number title body url state isDraft isCrossRepository mergeable mergeStateStatus reviewDecision "
    "headRefName baseRefName headRefOid baseRefOid updatedAt "
    "headRepository { nameWithOwner } "
    "author { login } "
    "labels(first: 50) { nodes { name } } "
    "reviewRequests(first: 50) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { requestedReviewer { "
    "... on User { login } ... on Bot { login } ... on Team { slug name } "
    "} } } "
    "latestReviews(first: 50) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id state submittedAt author { login } commit { oid } } } "
    "} } }"
)

PR_REVIEW_REQUESTS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "reviewRequests(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { requestedReviewer { "
    "... on User { login } ... on Bot { login } ... on Team { slug name } "
    "} } } } } }"
)

PR_LATEST_REVIEWS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "latestReviews(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id state submittedAt author { login } commit { oid } } "
    "} } } }"
)

THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String, $includeDiscussion: Boolean! = true) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "comments(first: 100) @include(if: $includeDiscussion) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id body createdAt updatedAt author { login } } "
    "} "
    "reviews(first: 100) @include(if: $includeDiscussion) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id state body submittedAt author { login } commit { oid } } "
    "} "
    "reviewThreads(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { "
    "id isResolved isOutdated path line originalLine startLine originalStartLine diffSide "
    "comments(first: 50) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id body createdAt updatedAt author { login } } "
    "} } } } } }"
)

PR_ISSUE_COMMENTS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "comments(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id body createdAt updatedAt author { login } } "
    "} } } }"
)

PR_REVIEWS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "reviews(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id state body submittedAt author { login } commit { oid } } "
    "} } } }"
)

THREAD_COMMENTS_QUERY = (
    "query($threadId: ID!, $cursor: String) { "
    "node(id: $threadId) { "
    "... on PullRequestReviewThread { "
    "comments(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { id body createdAt updatedAt author { login } } "
    "} } } }"
)

ENABLE_AUTO_MERGE_MUTATION = (
    "mutation($prId: ID!, $method: PullRequestMergeMethod!, $expectedHeadOid: GitObjectID) { "
    "enablePullRequestAutoMerge(input: {"
    "pullRequestId: $prId, mergeMethod: $method, expectedHeadOid: $expectedHeadOid"
    "}) { pullRequest { number autoMergeRequest { enabledAt mergeMethod } } } }"
)

MARK_READY_MUTATION = (
    "mutation($prId: ID!) { "
    "markPullRequestReadyForReview(input: {pullRequestId: $prId}) { "
    "pullRequest { number isDraft } } }"
)

THREAD_OWNER_QUERY = (
    "query($threadId: ID!) { "
    "node(id: $threadId) { "
    "... on PullRequestReviewThread { "
    "id pullRequest { number repository { nameWithOwner } } "
    "} } }"
)

RESOLVE_THREAD_MUTATION = (
    "mutation($threadId: ID!) { "
    "resolveReviewThread(input: {threadId: $threadId}) { "
    "thread { id isResolved } } }"
)

UNRESOLVE_THREAD_MUTATION = (
    "mutation($threadId: ID!) { "
    "unresolveReviewThread(input: {threadId: $threadId}) { "
    "thread { id isResolved } } }"
)

ADD_THREAD_REPLY_MUTATION = (
    "mutation($threadId: ID!, $body: String!) { "
    "addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $threadId, body: $body}) { "
    "comment { id url } } }"
)


def parse_repo_slug(value: str) -> tuple[str, str]:
    owner, sep, name = value.partition("/")
    if not sep or not owner or not name:
        raise argparse.ArgumentTypeError("repo must be 'owner/name'")
    return owner, name


def validate_repo_slug(value: str) -> str:
    parse_repo_slug(value)
    return value
