"""Tests for review-replay: blinding, matching, scoring, failures and the report, with fake commands."""

import json
import shlex
import sys
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parent / "review-replay-example" / "set.json"
# Each call takes the next answer of its list (the last one repeats) and keeps what it was given.
FAKE = """
import json, pathlib, sys
here = pathlib.Path(sys.argv[1])
case = json.load(sys.stdin)
name = case["head"][0]
calls = len(list(here.glob(f"{name}-*.json")))
seen = {"input": case, "cwd": str(pathlib.Path.cwd()), "model": sys.argv[2]}
(here / f"{name}-{calls}.json").write_text(json.dumps(seen))
answers = json.loads((here / "answers.json").read_text())[name]
print(answers[min(calls, len(answers) - 1)])
"""
NOTHING = json.dumps({"findings": []})
NO_REFERENCE = json.dumps({"points": {}, "traps": {}, "unsupported": []})


@pytest.fixture
def sut(load_script, monkeypatch):
    module = load_script("review-replay")
    monkeypatch.setattr(module.quality, "JUDGE_RETRY_S", 0)
    return module


def finding(severity="blocking"):
    return {"severity": severity, "text": "a finding"}


def review(*findings):
    return '{"findings": "a draft"}\nHere is the review.\n' + json.dumps({"findings": list(findings)})


def judged(unsupported=(), t1=(), **points):
    return json.dumps(
        {
            "points": {"p1": [], "p2": [], "p3": []} | points,
            "traps": {"t1": t1},
            "unsupported": unsupported,
        }
    )


@pytest.fixture
def replay(sut, tmp_path):
    """Return a function that runs the example set; answers are keyed by the first digit of the head."""

    def run(reviewer, judge=None, repeats=1):
        argv = [str(EXAMPLE), "--report", str(tmp_path / "report"), "--repeats", str(repeats)]
        for role, answers in (("reviewer", reviewer), ("judge", judge or {})):
            directory = tmp_path / role
            directory.mkdir()
            (directory / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
            command = shlex.join([sys.executable, "-c", FAKE, str(directory), "{model}"])
            argv += [f"--{role}", command, f"--{role}-model", f"{role}-model"]
        code = sut.main(argv)
        return code, json.loads((tmp_path / "report" / "results.json").read_text(encoding="utf-8"))

    return run


def seen(tmp_path, role):
    return [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / role).glob("[0-9]-*.json")]


def test_replay_scores_every_criterion_and_the_spread(replay, tmp_path):
    three = review(finding(), finding(), finding("nitpick"))
    code, result = replay(
        {"2": [three, three, NOTHING], "4": [NOTHING]},
        {"2": [judged(p1=[1], p3=[3], t1=[2]), judged(p1=[1], p2=[1])]},
        repeats=3,
    )
    assert code == 0
    assert result["metrics"] == {
        "Recall, human reviewers": [0.5, 1.0, 0.0],
        "Recall, AI-assisted reviewers": [1.0, 0.0, 0.0],
        "Trap hits": [1.0, 0.0, 0.0],
        "False blocks per PR": [0.5, 0.0, 0.0],
        "Findings per PR": [1.5, 1.5, 0.0],
        "Nitpicks per PR": [0.5, 0.5, 0.0],
    }
    text = (tmp_path / "report" / "report.md").read_text(encoding="utf-8")
    assert "| Recall, human reviewers | 0.50 | 1.00 | 0.00 | 0.50 | 1.00 |" in text
    assert "6 reviews, 2 judged" in text
    assert "alice 1, bob 1" in text


def test_the_reviewer_never_sees_the_reference(replay, tmp_path):
    replay({"2": [NOTHING], "4": [NOTHING]})
    calls = seen(tmp_path, "reviewer")
    assert len(calls) == 2
    for call in calls:
        assert call["model"] == "reviewer-model"
        assert set(call["input"]) == {"task", "repository", "base", "head", "diff", "commits"}
        assert not Path(call["cwd"]).is_relative_to(EXAMPLE.parents[2])


def test_the_judge_gets_only_scored_points_and_not_who_made_them(replay, tmp_path):
    replay({"2": [review(finding())], "4": [NOTHING]}, {"2": [judged()]})
    (call,) = seen(tmp_path, "judge")
    given = call["input"]
    assert [point["id"] for point in given["points"]] == ["p1", "p2", "p3"]
    assert all(set(item) == {"id", "text"} for item in given["points"] + given["traps"])
    assert given["findings"] == [{"number": 1, "severity": "blocking", "text": "a finding"}]


@pytest.mark.parametrize(
    ("severity", "unsupported", "expected"),
    [("blocking", [1], 0.5), ("blocking", [], 0.0), ("nitpick", [1], 0.0)],
)
def test_only_a_blocking_finding_is_a_false_block(replay, severity, unsupported, expected):
    _, result = replay({"2": [review(finding(severity))], "4": [NOTHING]}, {"2": [judged(unsupported)]})
    assert result["metrics"]["False blocks per PR"] == [expected]


def test_a_block_that_names_a_confirmed_point_is_not_false(replay):
    _, result = replay({"2": [review(finding())], "4": [NOTHING]}, {"2": [judged([1], p1=[1])]})
    assert result["metrics"]["False blocks per PR"] == [0.0]


@pytest.mark.parametrize("points", [{}, []])
def test_a_judge_may_answer_an_empty_reference_with_an_empty_list(replay, points):
    answer = json.dumps({"points": points, "traps": [], "unsupported": []})
    code, _ = replay({"2": [NOTHING], "4": [review(finding())]}, {"4": [answer]})
    assert code == 0


def test_trap_hits_are_unknown_without_a_trap(replay):
    _, result = replay({"2": ["no JSON"], "4": [NOTHING]})
    assert result["metrics"]["Trap hits"] == [None]


def test_a_block_on_a_pr_a_human_approved_without_a_point_is_false(replay):
    _, result = replay({"2": [NOTHING], "4": [review(finding())]}, {"4": [NO_REFERENCE]})
    assert result["metrics"]["False blocks per PR"] == [0.5]


@pytest.mark.parametrize("answer", ["no JSON", '{"findings": 1}', review(finding("major")), review({"text": "x"})])
def test_a_case_without_a_usable_review_is_dropped_from_every_repetition(replay, tmp_path, answer):
    code, result = replay({"2": [NOTHING, answer], "4": [review(finding("nitpick"))]}, {"4": [NO_REFERENCE]}, repeats=2)
    assert code == 1
    assert result["dropped"] == ["example/widgets#1"]
    assert result["metrics"]["Findings per PR"] == [1.0, 1.0]
    assert result["metrics"]["Recall, human reviewers"] == [None, None]
    assert "example/widgets#1" in (tmp_path / "report" / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "answer",
    [
        NO_REFERENCE,
        judged(p1=[2]),
        judged(p1=1),
        judged([0]),
        json.dumps({"points": ["p1", "p2", "p3"], "traps": {"t1": []}, "unsupported": []}),
    ],
)
def test_a_judge_answer_that_skips_a_point_or_invents_a_finding_is_refused(replay, answer):
    code, result = replay({"2": [review(finding())], "4": [NOTHING]}, {"2": [answer]})
    assert code == 1
    assert result["dropped"] == ["example/widgets#1"]


def test_one_broken_answer_is_asked_again(replay):
    code, _ = replay({"2": ["busy", NOTHING], "4": [NOTHING]})
    assert code == 0


@pytest.mark.parametrize(
    ("script", "timeout", "message"),
    [
        ("print('{}'); raise SystemExit('rate ' + 'limited')", 30, "CalledProcessError.*rate limited"),
        ("import time; time.sleep(30)", 0.5, "TimeoutExpired"),
    ],
)
def test_a_failed_or_hanging_command_gives_no_answer(sut, script, timeout, message):
    with pytest.raises(sut.NoAnswerError, match=message):
        sut.ask([sys.executable, "-c", script], {}, timeout, dict)


def test_a_failed_call_waits_before_the_next_attempt(sut, monkeypatch):
    waits = []
    monkeypatch.setattr(sut.quality, "JUDGE_RETRY_S", 30)
    monkeypatch.setattr(sut.time, "sleep", waits.append)
    with pytest.raises(sut.NoAnswerError):
        sut.ask([sys.executable, "-c", "pass"], {}, 30, dict)
    assert waits == [30, 30]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"--judge-model": "other/Model-A"}, "another model"),
        ({"--judge": "true"}, "{model}"),
        ({"--reviewer": "no-such-command {model}"}, "no-such-command"),
        ({"--repeats": "0"}, "--repeats"),
    ],
)
def test_a_misconfigured_run_is_refused_before_any_call(sut, tmp_path, capsys, overrides, message):
    options = {
        "--reviewer": "true {model}",
        "--judge": "true {model}",
        "--reviewer-model": "route/model-a",
        "--judge-model": "route/model-b",
        "--report": str(tmp_path / "report"),
    } | overrides
    with pytest.raises(SystemExit) as error:
        sut.main([str(EXAMPLE), *[part for option in options.items() for part in option]])
    assert error.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "report").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda cases: cases[0]["points"][0].update(catchability="diff-only"), "catchability"),
        (lambda cases: cases[0]["points"][0].update(id="p2"), "not unique"),
        (lambda cases: cases[1].update(number=1), "not unique"),
    ],
)
def test_a_broken_set_is_refused(sut, tmp_path, change, message):
    data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    change(data["cases"])
    for name in ("retry.diff", "retry.txt", "typo.diff", "typo.txt"):
        (tmp_path / name).touch()
    (tmp_path / "set.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        sut.read_set(tmp_path / "set.json")
