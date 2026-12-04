# Copyright SUSE LLC
# SPDX-License-Identifier: Apache-2.0
"""Tests for the review audit, against recorded GraphQL pages; no network and no real token."""

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import responses
from pytest_mock import MockerFixture

from review_assistant.audit import (
    DEFAULT_BOT,
    DEFAULT_LIMIT,
    GRAPHQL_API,
    Audit,
    AuditError,
    AuditScope,
    RepoAudit,
    read_repos,
    run_audit,
)
from review_assistant.cli import EXIT_FAILED, EXIT_OK, EXIT_USAGE, main
from review_assistant.github import GH_READ_ENV
from review_assistant.report import render_markdown, to_payload, write_report

REPO = "os-autoinst/openQA"
OTHER_REPO = "openSUSE/mtui"
TOKEN = "read-token-placeholder"
BOT = DEFAULT_BOT
HEAD = "a" * 40
SINCE = date(2026, 11, 1)
GENERATED = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)


def _review(
    review_id: int,
    *,
    state: str = "COMMENTED",
    commit: str | None = HEAD,
    body: str = "A finding.",
    submitted: str = "2026-11-20T11:00:00Z",
    author: str | None = BOT,
) -> dict[str, Any]:
    return {
        "id": review_id,
        "state": state,
        "commit": {"oid": commit} if commit is not None else None,
        "submittedAt": submitted,
        "body": body,
        "author": {"login": author} if author is not None else None,
    }


def _node(number: int, **overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "number": number,
        "state": "OPEN",
        "headRefOid": HEAD,
        "isDraft": False,
        "createdAt": "2026-11-18T10:00:00Z",
        "updatedAt": "2026-11-20T10:00:00Z",
        "mergedAt": None,
        "authorAssociation": "MEMBER",
        "author": {"login": "alice"},
        "reviews": {"nodes": []},
    }
    node.update(overrides)
    return node


def _response(nodes: list[dict[str, Any]], *, has_next: bool = False, cursor: str | None = None) -> dict[str, Any]:
    page_info = {"hasNextPage": has_next, "endCursor": cursor}
    return {"data": {"repository": {"pullRequests": {"pageInfo": page_info, "nodes": nodes}}}}


def _audit(repos: list[str], *, limit: int = DEFAULT_LIMIT) -> Audit:
    return run_audit(TOKEN, repos, AuditScope(since=SINCE, limit=limit, bot=BOT))


@pytest.fixture
def audit_cli(mocker: MockerFixture, tmp_path: Path) -> SimpleNamespace:
    mocker.patch("review_assistant.cli.make_non_dumpable")
    repos = tmp_path / "audit-repos.txt"
    repos.write_text(f"# repositories\n\n{REPO}\n{REPO}\n", encoding="utf-8")
    out = tmp_path / "out"
    argv = ["audit", "--since", "2026-11-01", "--repos-file", str(repos), "--out", str(out)]
    return SimpleNamespace(repos=repos, out=out, argv=argv)


def test_pages_are_followed_and_pulls_before_since_are_dropped() -> None:
    with responses.RequestsMock() as rsps:
        rsps.post(
            GRAPHQL_API,
            json=_response([_node(1), _node(2, updatedAt="2026-10-01T10:00:00Z")], has_next=True, cursor="page-2"),
        )
        rsps.post(GRAPHQL_API, json=_response([_node(3, updatedAt="2026-11-10T10:00:00Z")]))
        audit = _audit([REPO])
        bodies = []
        for call in rsps.calls:
            body = call.request.body
            assert isinstance(body, bytes)
            bodies.append(json.loads(body)["variables"])
    assert [pull.number for pull in audit.pulls] == [1, 3]
    assert [variables["cursor"] for variables in bodies] == [None, "page-2"]
    assert (bodies[0]["owner"], bodies[0]["name"]) == ("os-autoinst", "openQA")


def test_foreign_and_authorless_reviews_are_ignored() -> None:
    node = _node(
        1, author=None, reviews={"nodes": [_review(10), _review(11, author="alice"), _review(12, commit=None)]}
    )
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response([node]))
        audit = _audit([REPO])
    assert not audit.pulls[0].author
    assert [(review.review_id, review.commit) for review in audit.pulls[0].reviews] == [("10", HEAD), ("12", "")]


def test_unreadable_repo_is_reported_and_the_next_repo_is_still_audited() -> None:
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json={"errors": [{"message": "Could not resolve to a Repository"}]})
        rsps.post(GRAPHQL_API, json=_response([_node(1, reviews={"nodes": [_review(10)]})]))
        audit = _audit([OTHER_REPO, REPO])
    assert audit.unreadable == (audit.results[0],)
    assert "Could not resolve to a Repository" in (audit.results[0].error or "")
    assert audit.bot_reviews == 1


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"data": {"repository": None}}, id="repository-hidden"),
        pytest.param({"message": "Forbidden"}, id="http-403"),
    ],
)
def test_missing_or_refused_repository_is_unreadable(reply: dict[str, Any]) -> None:
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, status=403 if "message" in reply else 200, json=reply)
        audit = _audit([REPO])
    assert audit.unreadable[0].repo == REPO
    assert audit.bot_reviews == 0


def test_malformed_slug_fails_closed_without_a_request() -> None:
    with responses.RequestsMock() as rsps:
        audit = _audit(["no-slash"])
        assert not rsps.calls
    assert "not an owner/name slug" in (audit.unreadable[0].error or "")


def test_exclusions_are_counted_per_bucket_and_only_eligible_pulls_are_measured() -> None:
    nodes = [
        _node(1, isDraft=True),
        _node(2, author={"login": "dependabot[bot]"}),
        _node(3, author={"login": BOT}),
        _node(4, author={"login": "bob"}, createdAt="2026-09-01T10:00:00Z"),
        _node(5, author={"login": "carol"}, reviews={"nodes": [_review(15, body="A finding.")]}),
    ]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        payload = to_payload(_audit([REPO]))
    assert payload["pull_requests"] == 5
    assert payload["exclusions"] == {"bot-author": 1, "dependency-bot": 1, "draft": 1, "pre-coverage": 1}
    assert payload["flaws"]["F4"] == 0
    assert {row["number"]: row["exclusion"] for row in payload["rows"]} == {
        1: "draft",
        2: "dependency-bot",
        3: "bot-author",
        4: "pre-coverage",
        5: None,
    }


@pytest.mark.parametrize(
    ("states", "heads", "harmful"),
    [
        pytest.param(["APPROVED", "APPROVED"], 1, 1, id="double-approval"),
        pytest.param(["COMMENTED", "COMMENTED"], 1, 1, id="repeated-comment"),
        pytest.param(["COMMENTED", "APPROVED"], 1, 0, id="verdict-change"),
        pytest.param(["APPROVED"], 0, 0, id="single-review"),
    ],
)
def test_duplicate_verdicts_on_one_head_are_counted_per_head(states: list[str], heads: int, harmful: int) -> None:
    nodes = [_node(7, reviews={"nodes": [_review(20 + index, state=state) for index, state in enumerate(states)]})]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        payload = to_payload(_audit([REPO]))
    assert payload["flaws"]["F1"] == heads
    assert payload["flaws"]["harmful_duplicates"] == harmful


def test_repeated_and_bookkeeping_only_bodies_are_counted() -> None:
    bodies = ["A finding.", "A finding.", "", "Basis: reviewed the diff\n  "]
    nodes = [_node(7, reviews={"nodes": [_review(30 + index, body=body) for index, body in enumerate(bodies)]})]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        payload = to_payload(_audit([REPO]))
    assert payload["flaws"]["F2"] == 3


def test_merged_pull_without_a_review_on_the_merged_head_is_counted() -> None:
    nodes = [
        _node(
            1, state="MERGED", mergedAt="2026-11-21T10:00:00Z", headRefOid="b" * 40, reviews={"nodes": [_review(40)]}
        ),
        _node(2, state="MERGED", mergedAt="2026-11-21T10:00:00Z", headRefOid=HEAD, reviews={"nodes": [_review(41)]}),
    ]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        payload = to_payload(_audit([REPO]))
    assert payload["flaws"]["F3"] == 1


def test_a_full_review_page_is_reported_as_truncated() -> None:
    reviews = [_review(100 + index, body=f"finding {index}", commit=f"{index:040d}") for index in range(100)]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response([_node(8, reviews={"nodes": reviews})]))
        payload = to_payload(_audit([REPO]))
    assert payload["reviews_truncated_pulls"] == 1
    assert payload["flaws"]["F2"] == 0


def test_limit_stops_before_the_next_repository() -> None:
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response([_node(1, reviews={"nodes": [_review(50)]})]))
        audit = _audit([REPO, OTHER_REPO], limit=1)
        assert len(rsps.calls) == 1
    assert audit.truncated
    assert [result.repo for result in audit.results] == [REPO]


def test_an_exact_limit_is_not_truncated() -> None:
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response([_node(1, reviews={"nodes": [_review(50)]})]))
        audit = _audit([REPO], limit=1)
    assert not audit.truncated
    assert audit.bot_reviews == 1


def test_limit_drops_the_pull_that_exceeds_the_budget() -> None:
    nodes = [
        _node(1, reviews={"nodes": [_review(60), _review(61)]}),
        _node(2, reviews={"nodes": [_review(62)]}),
    ]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        audit = _audit([REPO], limit=2)
    assert [pull.number for pull in audit.pulls] == [1]
    assert audit.bot_reviews == 2
    assert audit.truncated


def test_report_files_carry_the_window_repository_list_and_flaw_rows(tmp_path: Path) -> None:
    nodes = [
        _node(1, isDraft=True),
        _node(2, reviews={"nodes": [_review(50)]}),
        _node(3, reviews={"nodes": [_review(51, author="alice")]}),
    ]
    with responses.RequestsMock() as rsps:
        rsps.post(GRAPHQL_API, json=_response(nodes))
        audit = _audit([REPO])
    out = tmp_path / "retro" / "2026-12-03"
    write_report(audit, out)
    payload = json.loads((out / "audit.json").read_text(encoding="utf-8"))
    markdown = (out / "audit.md").read_text(encoding="utf-8")
    assert payload["since"] == "2026-11-01"
    assert payload["repos"] == [REPO]
    assert payload["bot_reviews"] == 1
    assert payload["exclusions"] == {"draft": 1}
    assert f"`{REPO}`" in markdown
    assert "| F1 |" in markdown
    assert "| F6 | not in this audit: cycle logs |" in markdown
    assert "truncated at the limit: no" in markdown


def test_markdown_names_unreadable_repositories_and_an_empty_exclusion_list() -> None:
    audit = Audit(
        scope=AuditScope(since=SINCE, limit=10, bot=BOT),
        generated_at=GENERATED,
        repos=(REPO,),
        results=(RepoAudit(repo=REPO, error="boom"),),
        truncated=False,
    )
    markdown = render_markdown(audit, to_payload(audit))
    assert "Excluded: none" in markdown
    assert f"- `{REPO}`: boom" in markdown


def test_read_repos_skips_comments_blank_lines_and_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "repos.txt"
    path.write_text(f"# comment\n\n {REPO} \n{OTHER_REPO}\n{REPO}\n", encoding="utf-8")
    assert read_repos(path) == (REPO, OTHER_REPO)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty"),
        pytest.param("# only a comment\n\n", id="comments-only"),
    ],
)
def test_empty_repository_list_is_rejected(tmp_path: Path, content: str) -> None:
    path = tmp_path / "repos.txt"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(AuditError, match="names no repository"):
        read_repos(path)


def test_missing_repository_list_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AuditError, match="is unreadable"):
        read_repos(tmp_path / "absent.txt")


def test_audit_command_reads_the_token_and_repositories_and_writes_the_report(
    audit_cli: Any, mocker: MockerFixture
) -> None:
    mocker.patch.dict(os.environ, {GH_READ_ENV: TOKEN})
    audit = Audit(
        scope=AuditScope(since=SINCE, limit=DEFAULT_LIMIT, bot=BOT),
        generated_at=GENERATED,
        repos=(REPO,),
        results=(RepoAudit(repo=REPO),),
        truncated=False,
    )
    run = mocker.patch("review_assistant.cli.run_audit", return_value=audit)
    write = mocker.patch("review_assistant.cli.write_report")
    assert main(audit_cli.argv) == EXIT_OK
    assert run.call_args.args[:2] == (TOKEN, (REPO,))
    assert run.call_args.args[2] == AuditScope(since=SINCE, limit=DEFAULT_LIMIT, bot=BOT)
    write.assert_called_once_with(audit, audit_cli.out)


def test_audit_command_reports_an_unreadable_repository_and_fails(
    audit_cli: Any, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    mocker.patch.dict(os.environ, {GH_READ_ENV: TOKEN})
    audit = Audit(
        scope=AuditScope(since=SINCE, limit=DEFAULT_LIMIT, bot=BOT),
        generated_at=GENERATED,
        repos=(REPO,),
        results=(RepoAudit(repo=REPO, error="boom"),),
        truncated=False,
    )
    mocker.patch("review_assistant.cli.run_audit", return_value=audit)
    mocker.patch("review_assistant.cli.write_report")
    assert main(audit_cli.argv) == EXIT_FAILED
    assert f"error: {REPO} is unreadable: boom" in capsys.readouterr().err


def test_audit_command_needs_the_read_token(audit_cli: Any, mocker: MockerFixture) -> None:
    mocker.patch.dict(os.environ, {}, clear=True)
    run = mocker.patch("review_assistant.cli.run_audit")
    assert main(audit_cli.argv) == EXIT_USAGE
    run.assert_not_called()


def test_audit_command_rejects_an_empty_repository_list(
    audit_cli: Any, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    mocker.patch.dict(os.environ, {GH_READ_ENV: TOKEN})
    audit_cli.repos.write_text("", encoding="utf-8")
    run = mocker.patch("review_assistant.cli.run_audit")
    assert main(audit_cli.argv) == EXIT_USAGE
    assert "names no repository" in capsys.readouterr().err
    run.assert_not_called()
