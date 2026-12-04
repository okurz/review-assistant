# Copyright SUSE LLC
# SPDX-License-Identifier: Apache-2.0
"""Normalized summary and operator-facing report of the collected review audit."""

import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from review_assistant.audit import Audit, AuditedPull, BotReview, RepoAudit

DEPENDENCY_BOTS = frozenset({"dependabot[bot]", "renovate[bot]", "mergify[bot]"})
PRE_COVERAGE_GRACE = timedelta(days=7)
FLAW_TITLES = {
    "F1": "double review on one head",
    "F2": "empty or repeated body",
    "F3": "verdict never covers the merged head",
    "F4": "no review on eligible open pull requests",
    "F5": "whole-project gaps",
    "F6": "infrastructure loses reviews",
    "F7": "ledger drift",
    "F8": "queue starvation",
    "F9": "no closed loop",
    "F10": "project policies differ silently",
}
NOT_IN_AUDIT = {
    "F6": "cycle logs",
    "F7": "skipped.json and deferred.json",
    "F8": "waits.csv",
    "F9": "policy.jsonl (T11)",
    "F10": "the per-repository table below; the contract is T14",
}


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _exclusion_reason(pull: AuditedPull, *, bot: str, first_review_at: datetime | None) -> str | None:
    if pull.draft:
        return "draft"
    if pull.author in DEPENDENCY_BOTS:
        return "dependency-bot"
    if pull.author == bot:
        return "bot-author"
    if first_review_at is not None and _at(pull.created_at) < first_review_at - PRE_COVERAGE_GRACE:
        return "pre-coverage"
    return None


def _first_review_at(result: RepoAudit) -> datetime | None:
    stamps = [_at(review.submitted_at) for pull in result.pulls for review in pull.reviews]
    return min(stamps) if stamps else None


def _exclusion_map(audit: Audit) -> dict[tuple[str, int], str]:
    excluded: dict[tuple[str, int], str] = {}
    for result in audit.results:
        first = _first_review_at(result)
        for pull in result.pulls:
            reason = _exclusion_reason(pull, bot=audit.scope.bot, first_review_at=first)
            if reason is not None:
                excluded[pull.repo, pull.number] = reason
    return excluded


def _reviews_by_head(pull: AuditedPull) -> dict[str, list[BotReview]]:
    grouped: dict[str, list[BotReview]] = {}
    for review in pull.reviews:
        grouped.setdefault(review.commit, []).append(review)
    return grouped


def _is_harmful(reviews: Sequence[BotReview]) -> bool:
    approvals = sum(review.state == "APPROVED" for review in reviews)
    comments = sum(review.state == "COMMENTED" for review in reviews)
    return approvals > 1 or (comments > 1 and approvals == 0)


def _is_empty_body(body: str) -> bool:
    lines = [line for line in body.splitlines() if not line.strip().startswith("Basis:")]
    return not "".join(lines).strip()


def _body_flaws(pull: AuditedPull) -> int:
    seen: set[str] = set()
    count = 0
    for review in pull.reviews:
        if review.body in seen or _is_empty_body(review.body):
            count += 1
        seen.add(review.body)
    return count


def _flaw_counts(pulls: Sequence[AuditedPull]) -> dict[str, int]:
    duplicate_heads = [head for pull in pulls for head in _reviews_by_head(pull).values() if len(head) > 1]
    reviewed_repos = {pull.repo for pull in pulls if pull.reviews}
    return {
        "F1": len(duplicate_heads),
        "F2": sum(_body_flaws(pull) for pull in pulls),
        "F3": sum(
            1
            for pull in pulls
            if pull.merged_at is not None
            and pull.reviews
            and pull.head_oid not in {review.commit for review in pull.reviews}
        ),
        "F4": sum(1 for pull in pulls if pull.state == "OPEN" and not pull.reviews),
        "F5": len({pull.repo for pull in pulls} - reviewed_repos),
    }


def _harmful_duplicates(pulls: Sequence[AuditedPull]) -> int:
    return sum(
        1 for pull in pulls for reviews in _reviews_by_head(pull).values() if len(reviews) > 1 and _is_harmful(reviews)
    )


def _row(pull: AuditedPull, exclusion: str | None) -> dict[str, Any]:
    return {
        "repo": pull.repo,
        "number": pull.number,
        "state": pull.state,
        "head_oid": pull.head_oid,
        "author": pull.author,
        "author_association": pull.author_association,
        "draft": pull.draft,
        "created_at": pull.created_at,
        "merged_at": pull.merged_at,
        "exclusion": exclusion,
        "reviews": [
            {
                "id": review.review_id,
                "state": review.state,
                "commit": review.commit,
                "submitted_at": review.submitted_at,
                "body_bytes": len(review.body.encode()),
                "body_sha256": hashlib.sha256(review.body.encode()).hexdigest(),
            }
            for review in pull.reviews
        ],
    }


def to_payload(audit: Audit) -> dict[str, Any]:
    """Return the normalized audit rows and counts that audit.json carries."""
    excluded = _exclusion_map(audit)
    eligible = [pull for pull in audit.pulls if (pull.repo, pull.number) not in excluded]
    flaws = _flaw_counts(eligible) | {"harmful_duplicates": _harmful_duplicates(eligible)}
    return {
        "since": audit.scope.since.isoformat(),
        "generated_at": audit.generated_at.isoformat(),
        "bot": audit.scope.bot,
        "limit": audit.scope.limit,
        "repos": list(audit.repos),
        "pull_requests": len(audit.pulls),
        "bot_reviews": audit.bot_reviews,
        "truncated": audit.truncated,
        "reviews_truncated_pulls": sum(1 for pull in audit.pulls if pull.reviews_truncated),
        "unreadable": [{"repo": result.repo, "reason": result.error} for result in audit.unreadable],
        "exclusions": dict(Counter(excluded.values())),
        "flaws": flaws,
        "rows": [_row(pull, excluded.get((pull.repo, pull.number))) for pull in audit.pulls],
    }


def _flaw_rows(flaws: Mapping[str, Any]) -> Iterator[str]:
    for flaw, title in FLAW_TITLES.items():
        count = flaws.get(flaw)
        detail = str(count) if count is not None else f"not in this audit: {NOT_IN_AUDIT[flaw]}"
        yield f"| {flaw} | {detail} | {title} |"


def _repo_rows(audit: Audit, excluded: Mapping[tuple[str, int], str]) -> Iterator[str]:
    for result in audit.results:
        unreviewed = sum(
            1
            for pull in result.pulls
            if (pull.repo, pull.number) not in excluded and pull.state == "OPEN" and not pull.reviews
        )
        yield f"| `{result.repo}` | {len(result.pulls)} | {result.review_count} | {unreviewed} |"


def render_markdown(audit: Audit, payload: Mapping[str, Any]) -> str:
    """Render the operator-facing audit report with its window, repository list and flaw counts."""
    exclusions = payload["exclusions"]
    excluded = ", ".join(f"{reason} {count}" for reason, count in sorted(exclusions.items())) or "none"
    unreadable = "\n".join(f"- `{entry['repo']}`: {entry['reason']}" for entry in payload["unreadable"]) or "- none"
    excluded_map = _exclusion_map(audit)
    truncation = "yes" if payload["truncated"] else "no"
    lines = [
        f"# Review audit since {payload['since']}",
        "",
        (
            f"- Generated: {payload['generated_at']} by `{payload['bot']}`; review limit {payload['limit']}; "
            f"truncated at the limit: {truncation}"
        ),
        f"- Window: pull requests updated on or after {payload['since']}",
        f"- Repositories ({len(payload['repos'])}): " + ", ".join(f"`{repo}`" for repo in payload["repos"]),
        f"- Excluded: {excluded}",
        (
            f"- Pull requests {payload['pull_requests']}, bot reviews {payload['bot_reviews']}, "
            f"pulls with a truncated review list {payload['reviews_truncated_pulls']}"
        ),
        "- Unreadable:",
        unreadable,
        "",
        "## Flaw counts",
        "",
        "| Flaw | Count | Definition |",
        "|---|---|---|",
        *_flaw_rows(payload["flaws"]),
        "",
        "## Per repository",
        "",
        "| Repository | Pull requests | Bot reviews | Eligible open without review |",
        "|---|---|---|---|",
        *_repo_rows(audit, excluded_map),
        "",
    ]
    return "\n".join(lines)


def write_report(audit: Audit, out: Path) -> None:
    """Write audit.json and audit.md into out, creating the directory when absent."""
    payload = to_payload(audit)
    out.mkdir(parents=True, exist_ok=True)
    (out / "audit.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    (out / "audit.md").write_text(render_markdown(audit, payload), encoding="utf-8")
