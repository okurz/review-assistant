"""Tests for review-feedback: collection, trust, threshold gates and proposal PRs."""

import base64
import json

import pytest

LOGIN = "os-autoinst-review"
BASE_CHECKLIST = "Intro\nKeep this line.\nTail\n"


@pytest.fixture
def sut(load_script):
    return load_script("review-feedback")


@pytest.fixture(autouse=True)
def gh_as_bot_stub(tmp_path, monkeypatch):
    stub = tmp_path / "gh-as-bot"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("REVIEW_BOT_GH_AS_BOT", str(stub))
    monkeypatch.delenv("REVIEW_BOT_POST", raising=False)
    return stub


@pytest.fixture
def bot_cmd(gh_as_bot_stub) -> str:
    return str(gh_as_bot_stub)


@pytest.fixture
def state_path(tmp_path):
    return tmp_path / "feedback.sqlite"


@pytest.fixture
def conn(sut, state_path):
    connection = sut.connect(state_path)
    yield connection
    connection.close()


def event(
    sut,
    event_id="e1",
    *,
    repo="os-autoinst/openQA",
    pr=1,
    kind="thread_reply",
    actor="alice",
    association="MEMBER",
    trusted=True,
    body="Keep the explanation short.",
    permalink="https://github.com/os-autoinst/openQA/pull/1#discussion_r1",
    signal="comment",
    finding_class="verbosity",
):
    return sut.Event(
        id=event_id,
        repo=repo,
        pr=pr,
        kind=kind,
        actor=actor,
        association=association,
        trusted=trusted,
        target_path="public/openqa-cli.yaml",
        permalink=permalink,
        body=body,
        created_at="2026-12-01T00:00:00Z",
        signal=signal,
        finding_class=finding_class,
    )


def write_spec(tmp_path, **overrides):
    data = {
        "key": "verbosity-short",
        "title": "Keep finding explanations brief",
        "file": "review-checklist.md",
        "class": "verbosity",
        "old": "Keep this line.",
        "new": "Keep it brief.",
        "rationale": "Reviewers called the finding explanations verbose.",
        "expected_effect": "Shorter findings that keep the same evidence.",
    }
    data.update(overrides)
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def contents_payload(text: str, sha: str = "blob1") -> dict:
    return {
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "sha": sha,
    }


def comment(
    login,
    *,
    database_id=11,
    body="A finding.",
    association="MEMBER",
    path="public/openqa-cli.yaml",
    url=None,
    created="2026-12-01T00:00:00Z",
    reactions=(),
    reply_to=None,
):
    return {
        "id": f"C_{database_id}",
        "databaseId": database_id,
        "body": body,
        "path": path,
        "line": 10,
        "createdAt": created,
        "url": url
        or f"https://github.com/os-autoinst/openQA/pull/1#discussion_r{database_id}",
        "author": {"login": login} if login else None,
        "authorAssociation": association,
        "replyTo": {"id": reply_to} if reply_to else None,
        "reactions": {"nodes": list(reactions)},
    }


def reaction(content, login):
    return {"content": content, "user": {"login": login}}


def pull_node(*threads, number=1, repo="os-autoinst/openQA"):
    return {
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "updatedAt": "2026-12-01T00:00:00Z",
        "repository": {"nameWithOwner": repo},
        "reviewThreads": {"nodes": list(threads)},
    }


def search_node(number=1, repo="os-autoinst/openQA"):
    return {"number": number, "repository": {"nameWithOwner": repo}}


def threads_payload(*comments):
    return {
        "repository": {"pullRequest": {"reviewThreads": {"nodes": [thread(*comments)]}}}
    }


def thread(*comments, node="thread-1"):
    return {"id": node, "isResolved": False, "comments": {"nodes": list(comments)}}


def page(*nodes, has_next=False, cursor=""):
    return {
        "search": {
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
            "nodes": list(nodes),
        }
    }


def register_contents(
    fake_subprocess,
    bot_cmd,
    text=BASE_CHECKLIST,
    repo="os-autoinst/review-assistant",
    base="main",
):
    fake_subprocess.on(
        [bot_cmd, "api", f"repos/{repo}/contents/review-checklist.md?ref={base}"],
        stdout=json.dumps(contents_payload(text)),
    )


def test_gh_as_bot_prefers_the_env_override(sut, bot_cmd):
    assert sut.gh_as_bot() == bot_cmd


def test_gh_as_bot_falls_back_to_path_lookup(sut, monkeypatch):
    monkeypatch.delenv("REVIEW_BOT_GH_AS_BOT", raising=False)

    assert sut.gh_as_bot() == "gh-as-bot"


def test_search_scopes_cover_owners_and_repos(sut):
    assert sut.search_scopes(
        ["os-autoinst"], ["openSUSE/mtui"], LOGIN, "2026-09-01"
    ) == [
        "user:os-autoinst is:pr archived:false reviewed-by:os-autoinst-review updated:>=2026-09-01",
        "repo:openSUSE/mtui is:pr archived:false reviewed-by:os-autoinst-review updated:>=2026-09-01",
    ]


def test_extract_pull_collects_replies_after_bot_and_negative_reactions(
    sut, conn, bot_cmd, fake_subprocess
):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/alice/permission"],
        stdout=json.dumps({"permission": "write"}),
    )
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/bob/permission"],
        stdout=json.dumps({"permission": "read"}),
    )
    node = pull_node(
        thread(
            comment(
                "dave",
                database_id=1,
                body="Human root before the bot.",
                association="MEMBER",
            ),
            comment(
                LOGIN,
                database_id=2,
                body="Bot finding.",
                reactions=[
                    reaction("THUMBS_DOWN", "alice"),
                    reaction("THUMBS_UP", "bob"),
                    reaction("THUMBS_UP", LOGIN),
                ],
            ),
            comment(
                "carol",
                database_id=3,
                body="Very verbose explanation though.",
                association="COLLABORATOR",
                reply_to="C_2",
            ),
            comment(
                "erin",
                database_id=4,
                body="Also too long.",
                association="NONE",
                reply_to="C_2",
            ),
            comment(
                "gina",
                database_id=6,
                body="Human-to-human reply.",
                association="MEMBER",
                reply_to="C_3",
            ),
            node="t1",
        ),
        thread(comment("frank", database_id=5, body="No bot here."), node="t2"),
        thread(node="t3"),
    )

    events = sut.extract_pull(node, LOGIN, conn)

    by_id = {item.id: item for item in events}
    assert set(by_id) == {
        "reaction:2:alice:THUMBS_DOWN",
        "reaction:2:bob:THUMBS_UP",
        "reply:3",
        "reply:4",
    }
    assert by_id["reaction:2:alice:THUMBS_DOWN"].trusted is True
    assert by_id["reaction:2:alice:THUMBS_DOWN"].signal == "negative"
    assert by_id["reaction:2:bob:THUMBS_UP"].trusted is False
    assert by_id["reaction:2:bob:THUMBS_UP"].signal == "positive"
    assert by_id["reply:3"].trusted is True
    assert by_id["reply:3"].body == "Very verbose explanation though."
    assert by_id["reply:3"].target_path == "public/openqa-cli.yaml"
    assert by_id["reply:4"].trusted is False
    assert by_id["reaction:2:alice:THUMBS_DOWN"].target_path == "public/openqa-cli.yaml"


@pytest.mark.parametrize(
    "node",
    [
        {"number": 1},
        {"number": 1, "repository": "os-autoinst/openQA"},
        {
            "number": 1,
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
            "reviewThreads": [],
        },
        {
            "number": 1,
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
            "reviewThreads": {"nodes": [{"comments": None}]},
        },
        {
            "number": "not-an-int",
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
        },
        {
            "number": True,
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
            "reviewThreads": {
                "nodes": [
                    thread(
                        comment(LOGIN, database_id=2),
                        comment("alice", database_id=3),
                    )
                ]
            },
        },
        {
            "number": 0,
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
            "reviewThreads": {
                "nodes": [
                    thread(
                        comment(LOGIN, database_id=2),
                        comment("alice", database_id=3),
                    )
                ]
            },
        },
    ],
)
def test_extract_pull_skips_malformed_nodes(sut, conn, node):
    assert sut.extract_pull(node, LOGIN, conn) == []


@pytest.mark.parametrize("number", [True, 0, -1])
def test_collect_events_skips_invalid_pull_numbers(sut, conn, mocker, number):
    graphql = mocker.patch.object(
        sut,
        "graphql",
        return_value=page(
            {
                "number": number,
                "repository": {"nameWithOwner": "os-autoinst/openQA"},
            }
        ),
    )

    assert (
        sut.collect_events(
            conn, owners=[], repos=["os-autoinst/openQA"], since="2026-09-01", bot=LOGIN
        )
        == 0
    )
    assert graphql.call_count == 1


def test_queries_keep_nested_connections_within_node_budget(sut):
    assert "reviewThreads" not in sut.SEARCH_QUERY
    assert "reactions(first: 20)" in sut.THREADS_QUERY


@pytest.mark.parametrize(
    ("node", "context"),
    [
        (
            {
                "number": 1,
                "repository": {"nameWithOwner": "os-autoinst/openQA"},
                "reviewThreads": {
                    "pageInfo": {"hasNextPage": True},
                    "nodes": [],
                },
            },
            "reviewThreads",
        ),
        (
            {
                "number": 1,
                "repository": {"nameWithOwner": "os-autoinst/openQA"},
                "reviewThreads": {
                    "nodes": [
                        {
                            "comments": {
                                "pageInfo": {"hasNextPage": True},
                                "nodes": [],
                            }
                        }
                    ]
                },
            },
            "comments",
        ),
        (
            {
                "number": 1,
                "repository": {"nameWithOwner": "os-autoinst/openQA"},
                "reviewThreads": {
                    "nodes": [
                        {
                            "comments": {
                                "nodes": [
                                    comment(
                                        LOGIN,
                                        database_id=2,
                                        reactions=[],
                                    )
                                ]
                            }
                        }
                    ]
                },
            },
            "reactions",
        ),
    ],
)
def test_extract_pull_rejects_truncated_connections(sut, conn, node, context):
    if context == "reactions":
        node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["reactions"][
            "pageInfo"
        ] = {"hasNextPage": True}
    with pytest.raises(
        sut.FeedbackError, match=f"GraphQL connection truncated: .*{context}"
    ):
        sut.extract_pull(node, LOGIN, conn)


def test_collect_events_ignores_malformed_search_response(sut, conn, mocker):
    graphql = mocker.patch.object(sut, "graphql", return_value={"search": "yes"})

    assert (
        sut.collect_events(
            conn, owners=[], repos=["os-autoinst/openQA"], since="2026-09-01", bot=LOGIN
        )
        == 0
    )
    assert graphql.call_count == 1


def test_reaction_trust_is_cached_per_repository_and_login(
    sut, conn, bot_cmd, fake_subprocess
):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/alice/permission"],
        stdout=json.dumps({"permission": "admin"}),
    )
    node = pull_node(
        thread(
            comment(LOGIN, database_id=2, reactions=[reaction("THUMBS_DOWN", "alice")]),
            comment(LOGIN, database_id=3, reactions=[reaction("THUMBS_DOWN", "alice")]),
        )
    )

    first = sut.extract_pull(node, LOGIN, conn)
    second = sut.extract_pull(node, LOGIN, conn)

    assert [item.trusted for item in first] == [True, True]
    assert [item.trusted for item in second] == [True, True]
    assert (
        len(
            fake_subprocess.commands(
                [
                    bot_cmd,
                    "api",
                    "repos/os-autoinst/openQA/collaborators/alice/permission",
                ]
            )
        )
        == 1
    )


def test_reaction_trust_falls_back_to_false_on_permission_error(
    sut, conn, bot_cmd, fake_subprocess
):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/alice/permission"],
        stderr="not found",
        returncode=1,
    )
    node = pull_node(
        thread(
            comment(LOGIN, database_id=2, reactions=[reaction("THUMBS_DOWN", "alice")])
        )
    )

    events = sut.extract_pull(node, LOGIN, conn)

    assert events[0].trusted is False
    assert sut.cached_trust(conn, "os-autoinst/openQA", "alice") is None
    fake_subprocess._responses.clear()
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/alice/permission"],
        stdout=json.dumps({"permission": "write"}),
    )

    assert sut.actor_trusted(conn, "os-autoinst/openQA", "alice") is True


def test_collect_events_pages_dedupes_and_stores_replies(sut, conn, mocker):
    threads = (
        comment(LOGIN, database_id=2),
        comment("carol", database_id=3),
    )
    search_page_one = page(search_node(number=1), has_next=True, cursor="c1")
    search_page_two = page(search_node(number=2), cursor="")
    graphql = mocker.patch.object(
        sut,
        "graphql",
        side_effect=[
            search_page_one,
            threads_payload(*threads),
            search_page_two,
            threads_payload(),
            search_page_one,
            threads_payload(*threads),
            search_page_two,
            threads_payload(),
        ],
    )

    inserted = sut.collect_events(
        conn, owners=["os-autoinst"], repos=[], since="2026-09-01", bot=LOGIN
    )
    again = sut.collect_events(
        conn, owners=["os-autoinst"], repos=[], since="2026-09-01", bot=LOGIN
    )

    assert (inserted, again) == (1, 0)
    assert graphql.call_args_list[0].args[0] == sut.SEARCH_QUERY
    assert "cursor" not in graphql.call_args_list[0].kwargs
    assert graphql.call_args_list[1].args[0] == sut.THREADS_QUERY
    assert graphql.call_args_list[1].kwargs == {
        "owner": "os-autoinst",
        "name": "openQA",
        "number": 1,
    }
    assert graphql.call_args_list[2].kwargs["cursor"] == "c1"
    assert [item.id for item in sut.load_events(conn)] == ["reply:3"]


def test_collect_events_defaults_to_owners_and_skips_non_dict_nodes(sut, conn, mocker):
    threads = (
        comment(LOGIN, database_id=2),
        comment("carol", database_id=3),
    )

    def fake_graphql(query, **kwargs):
        if query == sut.SEARCH_QUERY:
            return page(None, search_node())
        return threads_payload(*threads)

    graphql = mocker.patch.object(sut, "graphql", side_effect=fake_graphql)

    inserted = sut.collect_events(
        conn, owners=[], repos=[], since="2026-09-01", bot=LOGIN
    )

    assert inserted == 1
    assert graphql.call_count == 4


def test_graphql_returns_data_and_reports_failures(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on(
        [bot_cmd, "api", "graphql"], stdout=json.dumps({"data": {"search": "yes"}})
    )

    assert sut.graphql("query", q="scope", number=7) == {"search": "yes"}
    assert fake_subprocess.commands([bot_cmd, "api", "graphql"])[0][4:] == [
        "query=query",
        "-f",
        "q=scope",
        "-F",
        "number=7",
    ]


def test_graphql_rejects_errors_and_failed_exit(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on(
        [bot_cmd, "api", "graphql"],
        stdout=json.dumps({"errors": [{"message": "nope"}]}),
    )

    with pytest.raises(sut.FeedbackError, match="graphql refused the call: nope"):
        sut.graphql("query")

    fake_subprocess._responses.clear()
    fake_subprocess.on([bot_cmd, "api", "graphql"], stderr="boom", returncode=1)

    with pytest.raises(sut.FeedbackError, match="graphql call failed: boom"):
        sut.graphql("query")


def test_api_json_builds_get_and_post_calls(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/o/r/pulls/1"], stdout=json.dumps({"state": "open"})
    )
    fake_subprocess.on(
        [bot_cmd, "api", "-X", "POST", "repos/o/r/pulls"],
        stdout=json.dumps({"number": 1}),
    )

    assert sut.api_json("GET", "repos/o/r/pulls/1") == {"state": "open"}
    assert sut.api_json("POST", "repos/o/r/pulls", {"title": "x"}) == {"number": 1}
    assert fake_subprocess.commands([bot_cmd, "api", "-X", "POST"])[0][-2:] == [
        "--input",
        "-",
    ]


def test_api_json_reports_bad_exit_invalid_json_and_empty_body(
    sut, bot_cmd, fake_subprocess
):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/o/r/pulls/1"], stderr="boom", returncode=1
    )

    with pytest.raises(
        sut.FeedbackError, match="api GET repos/o/r/pulls/1 failed: boom"
    ):
        sut.api_json("GET", "repos/o/r/pulls/1")

    fake_subprocess._responses.clear()
    fake_subprocess.on([bot_cmd, "api", "repos/o/r/pulls/2"], stdout="not-json")

    with pytest.raises(sut.FeedbackError, match="returned invalid JSON"):
        sut.api_json("GET", "repos/o/r/pulls/2")

    fake_subprocess._responses.clear()
    fake_subprocess.on([bot_cmd, "api", "repos/o/r/pulls/3"], stdout="")

    assert sut.api_json("GET", "repos/o/r/pulls/3") is None


def test_bot_login_returns_and_falls_back(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "user", "--jq", ".login"], stdout=f"{LOGIN}\n")
    assert sut.bot_login() == LOGIN

    fake_subprocess._responses.clear()
    fake_subprocess.on(
        [bot_cmd, "api", "user", "--jq", ".login"], stdout="", returncode=1
    )
    assert sut.bot_login() == LOGIN


def test_label_events_sets_class_and_rejects_unknown_ids_and_classes(sut, conn):
    sut.save_events(conn, [event(sut, "e1", finding_class="")])
    sut.save_events(conn, [event(sut, "e2", finding_class="")])

    assert sut.label_events(conn, "verbosity", ["e1", "e2"]) == 2
    assert [item.id for item in sut.load_events(conn, finding_class="verbosity")] == [
        "e1",
        "e2",
    ]

    with pytest.raises(sut.FeedbackError, match="unknown event id"):
        sut.label_events(conn, "verbosity", ["missing"])
    with pytest.raises(sut.FeedbackError, match="invalid class name"):
        sut.label_events(conn, "Bad Class", ["e1"])
    with pytest.raises(sut.FeedbackError, match="no event ids"):
        sut.label_events(conn, "verbosity", [])


def test_parse_since_accepts_iso_dates_and_rejects_bad_values(sut):
    assert sut.parse_since("2026-09-01") == "2026-09-01"

    with pytest.raises(sut.FeedbackError, match="invalid --since date"):
        sut.parse_since("yesterday")


@pytest.mark.parametrize(
    ("desc", "overrides", "match"),
    [
        ("missing title", {"title": ""}, "non-empty string 'title'"),
        ("bad key", {"key": "Bad Key"}, "invalid proposal key"),
        ("key trailing newline", {"key": "verbosity-short\n"}, "invalid proposal key"),
        ("bad class", {"class": "Bad Class"}, "invalid finding class"),
        ("class trailing newline", {"class": "verbosity\n"}, "invalid finding class"),
        (
            "file outside policy",
            {"file": "tools/verify-review-claims.py"},
            "file not allowed",
        ),
        ("foreign repo", {"repo": "openSUSE/mtui"}, "proposal repo must be"),
        ("foreign base", {"base": "develop"}, "proposal base must be"),
        ("non-boolean security", {"security": "false"}, "security must be a boolean"),
        ("numeric security", {"security": 1}, "security must be a boolean"),
        ("non-boolean draft", {"draft": "false"}, "draft must be a boolean"),
        ("multiline title", {"title": "two\nlines"}, "'title' must be one line"),
        ("multiline old", {"old": "two\nlines"}, "must be one line"),
        ("identical lines", {"old": "Same", "new": "Same"}, "identical"),
        ("empty evidence", {"evidence": []}, "non-empty list of event ids"),
        ("evidence not strings", {"evidence": [1]}, "non-empty list of event ids"),
    ],
)
def test_load_spec_rejects_invalid_specs(sut, tmp_path, desc, overrides, match):
    with pytest.raises(sut.FeedbackError, match=match):
        sut.load_spec(write_spec(tmp_path, **overrides))


def test_load_spec_applies_defaults_and_accepts_finding_class_alias(sut, tmp_path):
    spec = sut.load_spec(write_spec(tmp_path))
    assert (spec["repo"], spec["base"], spec["security"]) == (
        "os-autoinst/review-assistant",
        "main",
        False,
    )
    data = json.loads(write_spec(tmp_path).read_text(encoding="utf-8"))
    data.pop("class")
    data["finding_class"] = "verbosity"
    path = tmp_path / "alias.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert sut.load_spec(path)["class"] == "verbosity"


def test_load_spec_reports_unreadable_json(sut, tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{", encoding="utf-8")

    with pytest.raises(sut.FeedbackError, match="cannot read proposal spec"):
        sut.load_spec(path)

    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe")
    with pytest.raises(sut.FeedbackError, match="cannot read proposal spec"):
        sut.load_spec(binary)


def test_select_evidence_rejects_missing_unlabeled_and_wrong_class(sut, conn, tmp_path):
    sut.save_events(conn, [event(sut, "e1", finding_class="")])
    spec = sut.load_spec(write_spec(tmp_path, evidence=["e1"]))

    with pytest.raises(sut.FeedbackError, match="not labeled 'verbosity'"):
        sut.select_evidence(conn, spec)

    missing = sut.load_spec(write_spec(tmp_path, evidence=["nope"]))
    with pytest.raises(sut.FeedbackError, match="unknown evidence event id"):
        sut.select_evidence(conn, missing)

    absent = sut.load_spec(write_spec(tmp_path))
    with pytest.raises(sut.FeedbackError, match="no labeled evidence"):
        sut.select_evidence(conn, absent)


@pytest.mark.parametrize(
    ("desc", "events", "security", "match"),
    [
        (
            "one trusted reply is not enough",
            [("e1", "thread_reply", "alice", "MEMBER", True, 1, "comment")],
            False,
            "needs 2 distinct trusted reviewers or 2 pull requests",
        ),
        (
            "two untrusted replies do not count",
            [
                ("e1", "thread_reply", "alice", "NONE", False, 1, "comment"),
                ("e2", "thread_reply", "bob", "NONE", False, 1, "comment"),
            ],
            False,
            "no trusted feedback",
        ),
        (
            "positive reactions are not negative feedback",
            [
                ("e1", "reaction", "alice", "", True, 1, "positive"),
                ("e2", "reaction", "bob", "", True, 1, "positive"),
            ],
            False,
            "no trusted feedback",
        ),
    ],
)
def test_select_evidence_enforces_recurrence_threshold(
    sut, conn, tmp_path, desc, events, security, match
):
    stored = [
        event(
            sut,
            event_id,
            kind=kind,
            actor=actor,
            association=association,
            trusted=trusted,
            pr=pr,
            signal=signal,
        )
        for event_id, kind, actor, association, trusted, pr, signal in events
    ]
    sut.save_events(conn, stored)
    spec = sut.load_spec(write_spec(tmp_path, security=security))

    with pytest.raises(sut.FeedbackError, match=match):
        sut.select_evidence(conn, spec)


@pytest.mark.parametrize(
    ("desc", "events", "security"),
    [
        (
            "two trusted reviewers on one PR",
            [
                ("e1", "thread_reply", "alice", "MEMBER", True, 1, "comment"),
                ("e2", "thread_reply", "bob", "COLLABORATOR", True, 1, "comment"),
            ],
            False,
        ),
        (
            "one trusted reviewer on two PRs",
            [
                ("e1", "thread_reply", "alice", "MEMBER", True, 1, "comment"),
                ("e2", "thread_reply", "alice", "MEMBER", True, 2, "comment"),
            ],
            False,
        ),
        (
            "two trusted negative reactions",
            [
                ("e1", "reaction", "alice", "", True, 1, "negative"),
                ("e2", "reaction", "bob", "", True, 1, "negative"),
            ],
            False,
        ),
        (
            "security needs only one trusted event",
            [("e1", "thread_reply", "alice", "MEMBER", True, 1, "comment")],
            True,
        ),
    ],
)
def test_select_evidence_accepts_recurrence_or_security(
    sut, conn, tmp_path, desc, events, security
):
    stored = [
        event(
            sut,
            event_id,
            kind=kind,
            actor=actor,
            association=association,
            trusted=trusted,
            pr=pr,
            signal=signal,
        )
        for event_id, kind, actor, association, trusted, pr, signal in events
    ]
    sut.save_events(conn, stored)
    spec = sut.load_spec(write_spec(tmp_path, security=security))

    usable, actors, pulls = sut.select_evidence(conn, spec)

    assert [item.id for item in usable] == [item[0] for item in events]
    assert actors == len({item[2] for item in events})
    assert pulls == len({item[5] for item in events})


def test_replace_policy_line_replaces_one_full_line(sut):
    updated = sut.replace_policy_line(
        BASE_CHECKLIST, "Keep this line.", "Keep it brief.", "x.md"
    )
    assert updated == "Intro\nKeep it brief.\nTail\n"
    assert (
        sut.replace_policy_line("last line", "last line", "new line", "x.md")
        == "new line"
    )


@pytest.mark.parametrize(
    ("desc", "text", "old", "match"),
    [
        ("missing line", BASE_CHECKLIST, "Not there.", "found 0"),
        (
            "duplicate line",
            "Keep this line.\nKeep this line.\n",
            "Keep this line.",
            "found 2",
        ),
    ],
)
def test_replace_policy_line_reports_ambiguous_or_missing_lines(
    sut, desc, text, old, match
):
    with pytest.raises(sut.FeedbackError, match=match):
        sut.replace_policy_line(text, old, "New line.", "x.md")


def test_fetch_file_reads_and_decodes_contents(sut, bot_cmd, fake_subprocess):
    register_contents(fake_subprocess, bot_cmd)

    content, sha = sut.fetch_file(
        "os-autoinst/review-assistant", "review-checklist.md", "main"
    )

    assert (content, sha) == (BASE_CHECKLIST, "blob1")


def test_propose_dry_run_prints_plan_without_writes(
    sut, conn, tmp_path, bot_cmd, fake_subprocess
):
    sut.save_events(
        conn,
        [
            event(sut, "e1", actor="alice", pr=1),
            event(sut, "e2", actor="bob", pr=1),
        ],
    )
    register_contents(fake_subprocess, bot_cmd)

    result = sut.propose(conn, write_spec(tmp_path), post=False)

    assert result == {
        "status": "dry-run",
        "key": "verbosity-short",
        "repo": "os-autoinst/review-assistant",
        "file": "review-checklist.md",
        "actors": 2,
        "pulls": 1,
        "evidence": ["e1", "e2"],
        "old": "Keep this line.",
        "new": "Keep it brief.",
    }
    assert fake_subprocess.commands([bot_cmd, "api", "-X"]) == []
    assert len(fake_subprocess.commands([bot_cmd, "api"])) == 1


def test_propose_requires_post_gate_before_writes(
    sut, conn, tmp_path, bot_cmd, fake_subprocess
):
    sut.save_events(
        conn,
        [
            event(sut, "e1", actor="alice", pr=1),
            event(sut, "e2", actor="bob", pr=1),
        ],
    )
    register_contents(fake_subprocess, bot_cmd)

    with pytest.raises(sut.FeedbackError, match="--post requires REVIEW_BOT_POST=1"):
        sut.propose(conn, write_spec(tmp_path), post=True)

    assert fake_subprocess.commands([bot_cmd, "api", "-X"]) == []


def test_propose_post_creates_branch_commit_and_pull_request(
    sut, conn, tmp_path, monkeypatch, mocker
):
    sut.save_events(
        conn,
        [
            event(sut, "e1", actor="alice", pr=1),
            event(
                sut,
                "e2",
                actor="bob",
                pr=1,
                body="Same point from bob.",
                permalink="https://github.com/os-autoinst/openQA/pull/1#discussion_r2",
            ),
        ],
    )
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    calls = []

    def fake_api(method, endpoint, payload=None):
        calls.append((method, endpoint, payload))
        if method == "GET" and "/contents/" in endpoint:
            return contents_payload(BASE_CHECKLIST)
        if method == "GET" and "/pulls?head=" in endpoint:
            return []
        if method == "GET" and "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        if method == "GET" and "/git/matching-refs/" in endpoint:
            return []
        if method == "POST" and endpoint.endswith("/git/refs"):
            return {"ref": "refs/heads/review-feedback/verbosity-short"}
        if method == "PUT" and "/contents/" in endpoint:
            return {"content": {"sha": "new-blob"}}
        if method == "POST" and endpoint.endswith("/pulls"):
            return {
                "number": 42,
                "html_url": "https://github.com/os-autoinst/review-assistant/pull/42",
            }
        raise AssertionError((method, endpoint))

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    result = sut.propose(conn, write_spec(tmp_path), post=True)

    assert result["status"] == "created"
    assert (result["pr"], result["url"]) == (
        42,
        "https://github.com/os-autoinst/review-assistant/pull/42",
    )
    assert [(method, endpoint) for method, endpoint, _ in calls] == [
        (
            "GET",
            "repos/os-autoinst/review-assistant/contents/review-checklist.md?ref=main",
        ),
        (
            "GET",
            (
                "repos/os-autoinst/review-assistant/pulls?head=os-autoinst:"
                "review-feedback/verbosity-short&state=all&per_page=10"
            ),
        ),
        ("GET", "repos/os-autoinst/review-assistant/git/ref/heads/main"),
        (
            "GET",
            (
                "repos/os-autoinst/review-assistant/git/matching-refs/heads/"
                "review-feedback/verbosity-short"
            ),
        ),
        ("POST", "repos/os-autoinst/review-assistant/git/refs"),
        ("PUT", "repos/os-autoinst/review-assistant/contents/review-checklist.md"),
        ("POST", "repos/os-autoinst/review-assistant/pulls"),
    ]
    ref_payload = calls[4][2]
    assert ref_payload == {
        "ref": "refs/heads/review-feedback/verbosity-short",
        "sha": "base-sha",
    }
    put_payload = calls[5][2]
    assert put_payload["branch"] == "review-feedback/verbosity-short"
    assert put_payload["sha"] == "blob1"
    assert put_payload["message"] == "docs(review): Keep finding explanations brief"
    assert base64.b64decode(put_payload["content"]).decode("utf-8") == (
        "Intro\nKeep it brief.\nTail\n"
    )
    pr_payload = calls[6][2]
    assert pr_payload["title"] == "Proposal: Keep finding explanations brief"
    assert (pr_payload["head"], pr_payload["base"], pr_payload["draft"]) == (
        "review-feedback/verbosity-short",
        "main",
        False,
    )
    assert "Reviewers called the finding explanations verbose." in pr_payload["body"]
    assert (
        "https://github.com/os-autoinst/openQA/pull/1#discussion_r1"
        in pr_payload["body"]
    )
    assert "@alice" in pr_payload["body"]
    assert (
        "Trusted reviewers: 2; pull requests: 1; finding class: `verbosity`."
        in pr_payload["body"]
    )
    assert "Closing it records the proposal as rejected" in pr_payload["body"]
    row = sut.get_proposal(conn, "verbosity-short")
    assert (row["state"], row["pr"], row["url"], row["branch"]) == (
        "open",
        42,
        "https://github.com/os-autoinst/review-assistant/pull/42",
        "review-feedback/verbosity-short",
    )
    assert json.loads(row["evidence"]) == ["e1", "e2"]


def test_propose_reports_missing_base_sha(sut, conn, tmp_path, monkeypatch, mocker):
    sut.save_events(
        conn,
        [event(sut, "e1", actor="alice"), event(sut, "e2", actor="bob")],
    )
    monkeypatch.setenv("REVIEW_BOT_POST", "1")

    def fake_api(method, endpoint, payload=None):
        if "/contents/" in endpoint:
            return contents_payload(BASE_CHECKLIST)
        if "/pulls?head=" in endpoint:
            return []
        return {}

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    with pytest.raises(sut.FeedbackError, match="cannot resolve"):
        sut.propose(conn, write_spec(tmp_path), post=True)


@pytest.mark.parametrize("state", ["accepted", "rejected"])
def test_propose_skips_accepted_or_rejected_keys(sut, conn, tmp_path, state):
    spec = sut.load_spec(write_spec(tmp_path))
    sut.record_proposal(
        conn,
        spec,
        branch="review-feedback/verbosity-short",
        pr=42,
        url="https://example.test/pull/42",
        evidence=["e1"],
        state=state,
    )

    result = sut.propose(conn, write_spec(tmp_path), post=False)

    assert result == {
        "status": "skipped",
        "reason": f"proposal verbosity-short was {state}",
    }


@pytest.mark.parametrize(
    ("desc", "pull_payload", "expected_reason"),
    [
        ("still open", {"state": "open", "merged": False}, "proposal already open"),
        ("closed unmerged", {"state": "closed", "merged": False}, "was rejected"),
    ],
)
def test_propose_refreshes_existing_open_proposal(
    sut, conn, tmp_path, bot_cmd, fake_subprocess, desc, pull_payload, expected_reason
):
    spec = sut.load_spec(write_spec(tmp_path))
    sut.record_proposal(
        conn,
        spec,
        branch="review-feedback/verbosity-short",
        pr=42,
        url="https://example.test/pull/42",
        evidence=["e1"],
        state="open",
    )
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/review-assistant/pulls/42"],
        stdout=json.dumps(pull_payload),
    )

    result = sut.propose(conn, write_spec(tmp_path), post=False)

    assert result["status"] == "skipped"
    assert expected_reason in result["reason"]
    expected_state = "rejected" if "closed" in desc else "open"
    assert sut.get_proposal(conn, "verbosity-short")["state"] == expected_state


def test_sync_records_accepted_and_rejected_proposals(
    sut, conn, tmp_path, bot_cmd, fake_subprocess
):
    for key, pr in (("merged-key", 51), ("closed-key", 52)):
        spec = sut.load_spec(write_spec(tmp_path, key=key, title=f"Title {key}"))
        sut.record_proposal(
            conn,
            spec,
            branch=f"review-feedback/{key}",
            pr=pr,
            url=f"https://example.test/pull/{pr}",
            evidence=["e1"],
            state="open",
        )
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/review-assistant/pulls/51"],
        stdout=json.dumps({"state": "closed", "merged": True}),
    )
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/review-assistant/pulls/52"],
        stdout=json.dumps({"state": "closed", "merged": False}),
    )

    changes = sut.sync_proposals(conn)

    assert changes == [("closed-key", "rejected"), ("merged-key", "accepted")]
    assert sut.get_proposal(conn, "merged-key")["state"] == "accepted"
    assert sut.get_proposal(conn, "closed-key")["state"] == "rejected"
    assert sut.sync_proposals(conn) == []


def test_render_body_collapses_and_truncates_comment_text(sut, tmp_path):
    long_event = event(sut, "e1", body="word " * 100)
    body = sut.render_body(sut.load_spec(write_spec(tmp_path)), [long_event], 1, 1)

    assert "…" in body
    assert "word  word" not in body
    assert "Trusted reviewers: 1; pull requests: 1" in body


def test_main_collect_label_propose_and_sync(
    sut, state_path, tmp_path, bot_cmd, fake_subprocess, mocker, capsys
):
    threads = (
        comment(LOGIN, database_id=2),
        comment(
            "carol", database_id=3, body="Too verbose.", association="COLLABORATOR"
        ),
    )

    def fake_graphql(query, **kwargs):
        if query == sut.SEARCH_QUERY:
            return page(search_node())
        return threads_payload(*threads)

    mocker.patch.object(sut, "graphql", side_effect=fake_graphql)
    fake_subprocess.on([bot_cmd, "api", "user", "--jq", ".login"], stdout=f"{LOGIN}\n")

    assert (
        sut.main(["collect", "--state", str(state_path), "--since", "2026-09-01"]) == 0
    )
    assert "collected 1 new event(s)" in capsys.readouterr().out

    assert (
        sut.main(
            ["label", "--state", str(state_path), "--class", "verbosity", "reply:3"]
        )
        == 0
    )
    assert "labeled 1 event(s) as verbosity" in capsys.readouterr().out

    assert (
        sut.main(
            ["label", "--state", str(state_path), "--class", "verbosity", "missing"]
        )
        == 1
    )
    assert "unknown event id" in capsys.readouterr().err

    conn = sut.connect(state_path)
    sut.save_events(conn, [event(sut, "e9", actor="dave", pr=2)])
    sut.label_events(conn, "verbosity", ["e9"])
    register_contents(fake_subprocess, bot_cmd)
    assert (
        sut.main(
            ["propose", "--state", str(state_path), "--spec", str(write_spec(tmp_path))]
        )
        == 0
    )
    assert '"status": "dry-run"' in capsys.readouterr().out

    spec = sut.load_spec(write_spec(tmp_path, key="sync-key"))
    sut.record_proposal(
        conn,
        spec,
        branch="review-feedback/sync-key",
        pr=77,
        url="https://example.test/pull/77",
        evidence=["e1"],
        state="open",
    )
    conn.close()
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/review-assistant/pulls/77"],
        stdout=json.dumps({"state": "closed", "merged": False}),
    )
    assert sut.main(["sync", "--state", str(state_path)]) == 0
    assert "sync-key: rejected" in capsys.readouterr().out


def test_load_events_with_empty_ids_returns_empty(sut, conn):
    assert sut.load_events(conn, ids=[]) == []


def test_reaction_trust_invalid_permission_json_is_false(
    sut, conn, bot_cmd, fake_subprocess
):
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/openQA/collaborators/alice/permission"],
        stdout="not-json",
    )

    assert sut.actor_trusted(conn, "os-autoinst/openQA", "alice") is False
    assert sut.cached_trust(conn, "os-autoinst/openQA", "alice") is None


@pytest.mark.parametrize("cursor", ["", None])
def test_collect_events_rejects_stalled_search_pagination(sut, conn, mocker, cursor):
    threads = (
        comment(LOGIN, database_id=2),
        comment("carol", database_id=3),
    )

    def fake_graphql(query, **kwargs):
        if query == sut.SEARCH_QUERY:
            return page(search_node(), has_next=True, cursor=cursor)
        return threads_payload(*threads)

    graphql = mocker.patch.object(sut, "graphql", side_effect=fake_graphql)

    with pytest.raises(sut.FeedbackError, match="search pagination stalled"):
        sut.collect_events(
            conn, owners=[], repos=["os-autoinst/openQA"], since="2026-09-01", bot=LOGIN
        )
    assert graphql.call_count == 2


def test_collect_events_rejects_repeated_search_cursor(sut, conn, mocker):
    threads = (
        comment(LOGIN, database_id=2),
        comment("carol", database_id=3),
    )
    search_cursors = []

    def fake_graphql(query, **kwargs):
        if query == sut.SEARCH_QUERY:
            search_cursors.append(kwargs.get("cursor"))
            return page(search_node(), has_next=True, cursor="same")
        return threads_payload(*threads)

    mocker.patch.object(sut, "graphql", side_effect=fake_graphql)

    with pytest.raises(sut.FeedbackError, match="search pagination stalled"):
        sut.collect_events(
            conn, owners=[], repos=["os-autoinst/openQA"], since="2026-09-01", bot=LOGIN
        )
    assert search_cursors == [None, "same"]


def test_extract_pull_tolerates_non_string_scalar_fields(sut, conn):
    node = pull_node(
        thread(
            comment(
                LOGIN,
                database_id=2,
                reactions=[{"content": {"x": 1}, "user": {"login": 5}}],
            ),
            {
                "id": "C_3",
                "databaseId": 3,
                "body": None,
                "path": 5,
                "createdAt": None,
                "url": None,
                "author": {"login": "carol"},
                "authorAssociation": None,
                "replyTo": None,
                "reactions": {"nodes": []},
            },
            {
                "id": "C_4",
                "databaseId": {"bad": 1},
                "body": None,
                "path": None,
                "createdAt": None,
                "url": None,
                "author": {"login": "dave"},
                "authorAssociation": None,
                "replyTo": None,
                "reactions": {"nodes": []},
            },
            {
                "id": "C_5",
                "databaseId": 5,
                "body": "Reply with invalid container.",
                "path": None,
                "createdAt": None,
                "url": None,
                "author": {"login": "erin"},
                "authorAssociation": None,
                "replyTo": {"id": ["bad"]},
                "reactions": {"nodes": []},
            },
        )
    )

    events = sut.extract_pull(node, LOGIN, conn)

    assert [item.id for item in events] == ["reply:3", "reply:C_4"]
    assert (
        events[0].body,
        events[0].association,
        events[0].permalink,
        events[0].created_at,
    ) == ("", "", "", "")
    assert events[0].target_path == "public/openqa-cli.yaml"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"state": "open", "merged": False}, "open"),
        ({"state": "closed", "merged": False}, "rejected"),
        ({"state": "closed", "merged": "false"}, "rejected"),
        ({"state": "closed", "merged": True}, "accepted"),
        ({"state": "closed", "merged_at": "2026-12-01T00:00:00Z"}, "accepted"),
        ({"state": "closed", "merged_at": 5}, "rejected"),
    ],
)
def test_pull_state_maps_only_strict_states(sut, payload, expected):
    assert sut.pull_state(payload) == expected


def test_pull_state_rejects_invalid_state(sut):
    with pytest.raises(sut.FeedbackError, match="invalid state"):
        sut.pull_state({"state": "merged", "merged": False})


def test_default_since_is_a_valid_iso_date(sut):
    value = sut.default_since()

    assert sut.parse_since(value) == value


def test_load_spec_rejects_non_object_json(sut, tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(sut.FeedbackError, match="must be a JSON object"):
        sut.load_spec(path)


def test_fetch_file_reports_missing_content_and_bad_encoding(
    sut, bot_cmd, fake_subprocess
):
    endpoint = (
        "repos/os-autoinst/review-assistant/contents/review-checklist.md?ref=main"
    )
    for payload in ({"sha": "x"}, {"content": None}, {"content": 5}):
        fake_subprocess._responses.clear()
        fake_subprocess.on([bot_cmd, "api", endpoint], stdout=json.dumps(payload))
        with pytest.raises(sut.FeedbackError, match="cannot read"):
            sut.fetch_file(
                "os-autoinst/review-assistant", "review-checklist.md", "main"
            )

    fake_subprocess._responses.clear()
    fake_subprocess.on(
        [bot_cmd, "api", endpoint],
        stdout=json.dumps(
            {"content": base64.b64encode(b"\xff").decode("ascii"), "sha": "x"}
        ),
    )

    with pytest.raises(sut.FeedbackError, match="cannot decode"):
        sut.fetch_file("os-autoinst/review-assistant", "review-checklist.md", "main")


def test_refresh_proposal_without_pr_returns_state(sut, conn):
    assert sut.refresh_proposal(conn, {"pr": None, "state": "proposed"}) == "proposed"


def test_main_sync_without_proposals_reports_no_changes(sut, state_path, capsys):
    assert sut.main(["sync", "--state", str(state_path)]) == 0
    assert "no proposal changes" in capsys.readouterr().out


def test_create_proposal_pr_deletes_orphan_branch(sut, conn, tmp_path, mocker):
    spec = sut.load_spec(write_spec(tmp_path))
    calls = []

    def fake_api(method, endpoint, payload=None):
        calls.append((method, endpoint, payload))
        if method == "GET" and "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        if method == "GET" and "/git/matching-refs/" in endpoint:
            return [{"ref": "refs/heads/review-feedback/verbosity-short"}]
        if method == "DELETE":
            return {}
        if method == "POST" and endpoint.endswith("/git/refs"):
            return {}
        if method == "PUT":
            return {}
        if method == "POST" and endpoint.endswith("/pulls"):
            return {"number": 5, "html_url": "https://example.test/pull/5"}
        raise AssertionError((method, endpoint))

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    sut.create_proposal_pr(
        conn, spec, [event(sut, "e1")], 2, 1, BASE_CHECKLIST, "blob1"
    )

    endpoints = [(method, endpoint) for method, endpoint, _ in calls]
    delete = (
        "DELETE",
        (
            "repos/os-autoinst/review-assistant/git/refs/heads/"
            "review-feedback/verbosity-short"
        ),
    )
    assert delete in endpoints
    assert endpoints.index(delete) < endpoints.index(
        ("POST", "repos/os-autoinst/review-assistant/git/refs")
    )


def test_create_proposal_pr_rejects_non_list_matching_refs(sut, conn, tmp_path, mocker):
    spec = sut.load_spec(write_spec(tmp_path))

    def fake_api(method, endpoint, payload=None):
        if "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        return {"not": "a list"}

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    with pytest.raises(sut.FeedbackError, match="cannot list branches"):
        sut.create_proposal_pr(
            conn, spec, [event(sut, "e1")], 2, 1, BASE_CHECKLIST, "blob1"
        )


@pytest.mark.parametrize(
    ("pull", "match"),
    [
        (
            {"number": "5", "html_url": "https://example.test/pull/5"},
            "returned no number",
        ),
        (
            {"number": True, "html_url": "https://example.test/pull/5"},
            "returned no number",
        ),
        (
            {"number": 0, "html_url": "https://example.test/pull/5"},
            "returned no number",
        ),
        ({"number": 5, "html_url": ["bad"]}, None),
    ],
)
def test_create_proposal_pr_validates_created_pull_response(
    sut, conn, tmp_path, mocker, pull, match
):
    spec = sut.load_spec(write_spec(tmp_path))

    def fake_api(method, endpoint, payload=None):
        if "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        if "/git/matching-refs/" in endpoint:
            return []
        if endpoint.endswith("/pulls"):
            return pull
        if method in ("POST", "PUT"):
            return {}
        raise AssertionError((method, endpoint))

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    if match:
        with pytest.raises(sut.FeedbackError, match=match):
            sut.create_proposal_pr(
                conn, spec, [event(sut, "e1")], 2, 1, BASE_CHECKLIST, "blob1"
            )
        return

    sut.create_proposal_pr(
        conn, spec, [event(sut, "e1")], 2, 1, BASE_CHECKLIST, "blob1"
    )
    assert sut.get_proposal(conn, "verbosity-short")["url"] == ""


def test_propose_returns_coerced_url_for_created_pr(
    sut, conn, tmp_path, monkeypatch, mocker
):
    sut.save_events(
        conn,
        [event(sut, "e1", actor="alice", pr=1), event(sut, "e2", actor="bob", pr=1)],
    )
    monkeypatch.setenv("REVIEW_BOT_POST", "1")

    def fake_api(method, endpoint, payload=None):
        if method == "GET" and "/contents/" in endpoint:
            return contents_payload(BASE_CHECKLIST)
        if method == "GET" and "/pulls?head=" in endpoint:
            return []
        if method == "GET" and "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        if method == "GET" and "/git/matching-refs/" in endpoint:
            return []
        if method == "POST" and endpoint.endswith("/git/refs"):
            return {}
        if method == "PUT":
            return {}
        if method == "POST" and endpoint.endswith("/pulls"):
            return {"number": 5, "html_url": ["bad"]}
        raise AssertionError((method, endpoint))

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    result = sut.propose(conn, write_spec(tmp_path), post=True)

    assert (result["status"], result["pr"], result["url"]) == ("created", 5, "")


def test_graphql_rejects_invalid_json_and_non_objects(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "graphql"], stdout="not-json")

    with pytest.raises(sut.FeedbackError, match="graphql returned invalid JSON"):
        sut.graphql("query")

    fake_subprocess._responses.clear()
    fake_subprocess.on([bot_cmd, "api", "graphql"], stdout="[]")

    with pytest.raises(sut.FeedbackError, match="non-object JSON response"):
        sut.graphql("query")

    for bad_data in ("not-a-map", [], False, 0):
        fake_subprocess._responses.clear()
        fake_subprocess.on(
            [bot_cmd, "api", "graphql"], stdout=json.dumps({"data": bad_data})
        )
        with pytest.raises(sut.FeedbackError, match="non-object data mapping"):
            sut.graphql("query")


def test_run_reports_missing_binary_and_timeout(sut, mocker):
    with pytest.raises(sut.FeedbackError, match="cannot run /does/not/exist"):
        sut.run(["/does/not/exist"])

    mocker.patch.object(
        sut.subprocess,
        "run",
        side_effect=sut.subprocess.TimeoutExpired("gh-as-bot", 120),
    )

    with pytest.raises(sut.FeedbackError, match="command timed out: gh-as-bot"):
        sut.run(["gh-as-bot"])


def test_api_json_posts_payload_on_stdin(sut, mocker):
    fake_run = mocker.patch.object(
        sut,
        "run",
        return_value=sut.subprocess.CompletedProcess([], 0, "{}", ""),
    )

    sut.api_json("POST", "repos/o/r/pulls", {"title": "x"})

    args, kwargs = fake_run.call_args
    assert args[0][-2:] == ["--input", "-"]
    assert kwargs["input_text"] == '{"title": "x"}'


def test_save_events_refreshes_fields_and_clears_label_only_on_edit(sut, conn):
    sut.save_events(
        conn,
        [event(sut, "e1", trusted=False, body="same", finding_class="")],
    )
    sut.label_events(conn, "verbosity", ["e1"])

    inserted = sut.save_events(
        conn,
        [event(sut, "e1", trusted=True, body="same", finding_class="")],
    )
    stored = sut.load_events(conn)[0]
    assert inserted == 0
    assert (stored.trusted, stored.body, stored.finding_class) == (
        True,
        "same",
        "verbosity",
    )

    sut.save_events(
        conn,
        [event(sut, "e1", trusted=True, body="edited", finding_class="")],
    )
    stored = sut.load_events(conn)[0]
    assert (stored.body, stored.finding_class) == ("edited", "")


def test_propose_post_threshold_failure_makes_no_github_calls(
    sut, conn, tmp_path, monkeypatch, bot_cmd, fake_subprocess
):
    sut.save_events(conn, [event(sut, "e1", actor="alice", pr=1)])
    monkeypatch.setenv("REVIEW_BOT_POST", "1")

    with pytest.raises(sut.FeedbackError, match="needs 2 distinct trusted reviewers"):
        sut.propose(conn, write_spec(tmp_path), post=True)

    assert fake_subprocess.commands([bot_cmd]) == []


@pytest.mark.parametrize(
    ("desc", "pull", "expected_url"),
    [
        (
            "closed",
            {
                "number": 9,
                "state": "closed",
                "merged": False,
                "html_url": "https://example.test/pull/9",
                "head": {"ref": "review-feedback/verbosity-short"},
            },
            "https://example.test/pull/9",
        ),
        (
            "invalid number string",
            {
                "number": "9",
                "state": "closed",
                "merged": False,
                "html_url": "https://example.test/pull/9",
                "head": {"ref": "review-feedback/verbosity-short"},
            },
            None,
        ),
        (
            "invalid number bool",
            {
                "number": True,
                "state": "closed",
                "merged": False,
                "html_url": "https://example.test/pull/9",
                "head": {"ref": "review-feedback/verbosity-short"},
            },
            None,
        ),
        (
            "invalid number zero",
            {
                "number": 0,
                "state": "closed",
                "merged": False,
                "html_url": "https://example.test/pull/9",
                "head": {"ref": "review-feedback/verbosity-short"},
            },
            None,
        ),
        (
            "invalid url",
            {
                "number": 9,
                "state": "closed",
                "merged": False,
                "html_url": 9,
                "head": {"ref": "review-feedback/verbosity-short"},
            },
            "",
        ),
    ],
)
def test_propose_post_discovers_closed_proposal_without_local_state(
    sut, conn, tmp_path, monkeypatch, bot_cmd, fake_subprocess, desc, pull, expected_url
):
    sut.save_events(
        conn,
        [event(sut, "e1", actor="alice", pr=1), event(sut, "e2", actor="bob", pr=1)],
    )
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    register_contents(fake_subprocess, bot_cmd)
    endpoint = (
        "repos/os-autoinst/review-assistant/pulls?head=os-autoinst:"
        "review-feedback/verbosity-short&state=all&per_page=10"
    )
    fake_subprocess.on([bot_cmd, "api", endpoint], stdout=json.dumps([pull]))

    if expected_url is None:
        with pytest.raises(sut.FeedbackError, match="has no valid number"):
            sut.propose(conn, write_spec(tmp_path), post=True)
        return

    result = sut.propose(conn, write_spec(tmp_path), post=True)

    assert result == {
        "status": "skipped",
        "reason": "proposal verbosity-short was rejected",
    }
    row = sut.get_proposal(conn, "verbosity-short")
    assert (row["state"], row["pr"], row["url"]) == (
        "rejected",
        9,
        expected_url,
    )
    assert fake_subprocess.commands([bot_cmd, "api", "-X"]) == []


def test_find_branch_pull_rejects_non_list_and_ignores_other_heads(sut, mocker):
    mocker.patch.object(sut, "api_json", return_value={"not": "a list"})
    with pytest.raises(sut.FeedbackError, match="non-list response"):
        sut.find_branch_pull("os-autoinst/review-assistant", "review-feedback/x")

    other = [
        {"head": {"ref": "other-branch"}, "number": 1},
        {"head": "bad", "number": 2},
    ]
    mocker.patch.object(sut, "api_json", return_value=other)
    assert (
        sut.find_branch_pull("os-autoinst/review-assistant", "review-feedback/x")
        is None
    )


def test_refresh_proposal_rejects_non_object_pull_response(sut, conn, mocker):
    mocker.patch.object(sut, "api_json", return_value=["not-a-map"])
    with pytest.raises(sut.FeedbackError, match="non-object response"):
        sut.refresh_proposal(
            conn,
            {
                "key": "k",
                "repo": "os-autoinst/review-assistant",
                "pr": 1,
                "state": "open",
            },
        )


def test_sync_stops_and_reports_api_failure(
    sut, conn, tmp_path, bot_cmd, fake_subprocess
):
    spec = sut.load_spec(write_spec(tmp_path, key="broken-key"))
    sut.record_proposal(
        conn,
        spec,
        branch="review-feedback/broken-key",
        pr=88,
        url="https://example.test/pull/88",
        evidence=["e1"],
        state="open",
    )
    fake_subprocess.on(
        [bot_cmd, "api", "repos/os-autoinst/review-assistant/pulls/88"],
        stderr="boom",
        returncode=1,
    )

    with pytest.raises(sut.FeedbackError, match="api GET .* failed: boom"):
        sut.sync_proposals(conn)
    assert sut.get_proposal(conn, "broken-key")["state"] == "open"


def test_propose_recovers_existing_proposed_state_without_pr(
    sut, conn, tmp_path, monkeypatch, mocker
):
    sut.save_events(
        conn,
        [event(sut, "e1", actor="alice", pr=1), event(sut, "e2", actor="bob", pr=1)],
    )
    spec = sut.load_spec(write_spec(tmp_path))
    sut.record_proposal(
        conn,
        spec,
        branch="review-feedback/verbosity-short",
        pr=None,
        url="",
        evidence=[],
        state="proposed",
    )
    monkeypatch.setenv("REVIEW_BOT_POST", "1")

    def fake_api(method, endpoint, payload=None):
        if method == "GET" and "/contents/" in endpoint:
            return contents_payload(BASE_CHECKLIST)
        if method == "GET" and "/pulls?head=" in endpoint:
            return []
        if method == "GET" and "/git/ref/" in endpoint:
            return {"object": {"sha": "base-sha"}}
        if method == "GET" and "/git/matching-refs/" in endpoint:
            return []
        if method == "POST" and endpoint.endswith("/git/refs"):
            return {}
        if method == "PUT":
            return {}
        if method == "POST" and endpoint.endswith("/pulls"):
            return {"number": 7, "html_url": "https://example.test/pull/7"}
        raise AssertionError((method, endpoint))

    mocker.patch.object(sut, "api_json", side_effect=fake_api)

    result = sut.propose(conn, write_spec(tmp_path), post=True)

    assert result["status"] == "created"
    assert result["pr"] == 7
    row = sut.get_proposal(conn, "verbosity-short")
    assert (row["state"], row["pr"]) == ("open", 7)
