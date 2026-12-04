# Copyright SUSE LLC
# SPDX-License-Identifier: Apache-2.0
"""Read-only collection of the bot's posted reviews, per pull request head, across repositories."""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import requests
from pydantic import BaseModel, ConfigDict

from review_assistant.github import JSON_ACCEPT, TIMEOUT_SECONDS

GRAPHQL_API = "https://api.github.com/graphql"
REVIEWS_PER_PULL = 100
DEFAULT_LIMIT = 1000
DEFAULT_BOT = "os-autoinst-review"
AUDIT_QUERY = f"""
query AuditRepo($owner: String!, $name: String!, $cursor: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(first: 100, after: $cursor, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        number state headRefOid isDraft createdAt updatedAt mergedAt authorAssociation
        author {{ login }}
        reviews(last: {REVIEWS_PER_PULL}) {{
          nodes {{ id state submittedAt body author {{ login }} commit {{ oid }} }}
        }}
      }}
    }}
  }}
}}
"""


class AuditError(RuntimeError):
    """A repository, a repository list or the GitHub API could not be audited."""


class BotReview(BaseModel):
    """One review the bot submitted on a pull request."""

    model_config = ConfigDict(frozen=True)

    review_id: str
    state: str
    commit: str
    submitted_at: str
    body: str


class AuditedPull(BaseModel):
    """One pull request with only the bot's reviews and its eligibility inputs."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    state: str
    head_oid: str
    author: str
    author_association: str
    draft: bool
    created_at: str
    updated_at: str
    merged_at: str | None
    reviews: tuple[BotReview, ...]
    reviews_truncated: bool


class RepoAudit(BaseModel):
    """The audit result of one repository; error names why it is unreadable."""

    model_config = ConfigDict(frozen=True)

    repo: str
    pulls: tuple[AuditedPull, ...] = ()
    truncated: bool = False
    error: str | None = None

    @property
    def review_count(self) -> int:
        """Number of bot reviews collected in this repository."""
        return sum(len(pull.reviews) for pull in self.pulls)


@dataclass(frozen=True)
class AuditScope:
    """The approved audit window, review budget and bot login."""

    since: date
    limit: int
    bot: str


class Audit(BaseModel):
    """The audit result over every requested repository."""

    model_config = ConfigDict(frozen=True)

    scope: AuditScope
    generated_at: datetime
    repos: tuple[str, ...]
    results: tuple[RepoAudit, ...]
    truncated: bool

    @property
    def pulls(self) -> tuple[AuditedPull, ...]:
        """Every audited pull request, readable repositories only."""
        return tuple(pull for result in self.results for pull in result.pulls)

    @property
    def bot_reviews(self) -> int:
        """Number of bot reviews collected."""
        return sum(result.review_count for result in self.results)

    @property
    def unreadable(self) -> tuple[RepoAudit, ...]:
        """Repositories that could not be audited."""
        return tuple(result for result in self.results if result.error)


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _since_start(since: date) -> datetime:
    return datetime.combine(since, time.min, tzinfo=UTC)


def _query(token: str, variables: Mapping[str, str | None]) -> dict[str, Any] | None:
    response = requests.post(
        GRAPHQL_API,
        json={"query": AUDIT_QUERY, "variables": dict(variables)},
        headers={"Authorization": f"Bearer {token}", "Accept": JSON_ACCEPT},
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload: dict[str, Any] = response.json()
    errors = payload.get("errors") or []
    if errors:
        messages = "; ".join(error.get("message", "") for error in errors)
        msg = f"GitHub GraphQL refuses this repository: {messages}"
        raise AuditError(msg)
    data: dict[str, Any] = payload["data"]
    repository: dict[str, Any] | None = data["repository"]
    return repository


def _page(token: str, slug: str, cursor: str | None) -> dict[str, Any]:
    owner, _, name = slug.partition("/")
    if not owner or not name:
        msg = f"repository {slug} is not an owner/name slug"
        raise AuditError(msg)
    repository = _query(token, {"owner": owner, "name": name, "cursor": cursor})
    if repository is None:
        msg = f"repository {slug} is not readable with this token"
        raise AuditError(msg)
    connection: dict[str, Any] = repository["pullRequests"]
    return connection


def _bot_reviews(node: Mapping[str, Any], bot: str) -> tuple[BotReview, ...]:
    reviews = [
        BotReview(
            review_id=str(item["id"]),
            state=item["state"],
            commit=(item["commit"] or {}).get("oid", ""),
            submitted_at=item["submittedAt"],
            body=item["body"] or "",
        )
        for item in node["reviews"]["nodes"]
        if (item["author"] or {}).get("login") == bot
    ]
    return tuple(reviews)


def _to_pull(slug: str, node: Mapping[str, Any], bot: str) -> AuditedPull:
    author: Mapping[str, Any] = node["author"] or {}
    return AuditedPull(
        repo=slug,
        number=node["number"],
        state=node["state"],
        head_oid=node["headRefOid"],
        author=author.get("login", ""),
        author_association=node["authorAssociation"],
        draft=node["isDraft"],
        created_at=node["createdAt"],
        updated_at=node["updatedAt"],
        merged_at=node["mergedAt"],
        reviews=_bot_reviews(node, bot),
        reviews_truncated=len(node["reviews"]["nodes"]) >= REVIEWS_PER_PULL,
    )


def _iter_pulls(token: str, slug: str, scope: AuditScope) -> Iterator[AuditedPull]:
    cursor: str | None = None
    start = _since_start(scope.since)
    while True:
        page = _page(token, slug, cursor)
        for node in page["nodes"]:
            pull = _to_pull(slug, node, scope.bot)
            if _timestamp(pull.updated_at) >= start:
                yield pull
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]


def _fill(pulls: Iterable[AuditedPull], budget: int) -> tuple[list[AuditedPull], bool]:
    kept: list[AuditedPull] = []
    used = 0
    for pull in pulls:
        if used + len(pull.reviews) > budget:
            return kept, True
        kept.append(pull)
        used += len(pull.reviews)
    return kept, False


def audit_repo(token: str, slug: str, *, scope: AuditScope, budget: int) -> RepoAudit:
    """Audit one repository, reporting an unreadable repository instead of raising."""
    try:
        pulls, truncated = _fill(_iter_pulls(token, slug, scope), budget)
    except (AuditError, requests.RequestException, KeyError, ValueError) as error:
        return RepoAudit(repo=slug, error=str(error))
    return RepoAudit(repo=slug, pulls=tuple(pulls), truncated=truncated)


def run_audit(token: str, repos: Sequence[str], scope: AuditScope) -> Audit:
    """Audit repositories over pull requests updated since the scope date, capped at its review limit."""
    results: list[RepoAudit] = []
    budget = scope.limit
    for slug in repos:
        if budget <= 0:
            break
        result = audit_repo(token, slug, scope=scope, budget=budget)
        results.append(result)
        budget -= result.review_count
    return Audit(
        scope=scope,
        generated_at=datetime.now(tz=UTC),
        repos=tuple(repos),
        results=tuple(results),
        truncated=any(result.truncated for result in results) or len(results) < len(repos),
    )


def read_repos(path: Path) -> tuple[str, ...]:
    """Read repository slugs from a text file, one per line; blank lines and # comments are skipped."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        msg = f"repository list {path} is unreadable: {error}"
        raise AuditError(msg) from None
    repos = tuple(dict.fromkeys(line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")))
    if not repos:
        msg = f"repository list {path} names no repository"
        raise AuditError(msg)
    return repos
