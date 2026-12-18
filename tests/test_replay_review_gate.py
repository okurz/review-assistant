"""Cover replaying stored review sessions through two gate versions."""

import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parent.parent / "tools" / "replay-review-gate.py"


@pytest.fixture
def replay_module():
    loader = importlib.machinery.SourceFileLoader("replay_review_gate", str(TOOL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


def write_session(root, cycle, slug, *, report="", gate=None):
    directory = root / cycle
    directory.mkdir(parents=True, exist_ok=True)
    for name in (
        "md",
        "report.md",
        "evidence.log",
        "threads.json",
        "replies.json",
        "inline.json",
    ):
        path = directory / f"{slug}.{name}"
        path.write_text(report if name == "report.md" else "{}", encoding="utf-8")
    if gate is not None:
        (directory / f"{slug}.gate.json").write_text(json.dumps(gate), encoding="utf-8")
    return directory


def fake_gate(path, *, errors, env_name=None):
    check = ""
    if env_name:
        check = (
            f"if {env_name!r} in os.environ: "
            f'errors.append("{env_name} leaked into gate")\n'
        )
    path.write_text(
        "import json, os\n"
        f"errors = {errors!r}\n" + check + "print(json.dumps({'errors': errors}))\n",
        encoding="utf-8",
    )
    return path


def test_parse_slug_splits_owner_repo_and_number(replay_module):
    assert replay_module.parse_slug("openSUSE-mtui-1132") == ("openSUSE/mtui", 1132)
    assert replay_module.parse_slug("owner-repo-1") == ("owner/repo", 1)


def test_session_identity_prefers_a_pull_url_in_the_session_files(
    replay_module, tmp_path
):
    write_session(
        tmp_path,
        "cycle",
        "os-autoinst-openQA-8275",
        gate={"body": "see https://github.com/other/project/pull/9"},
    )

    assert replay_module.session_identity(
        "os-autoinst-openQA-8275", tmp_path / "cycle"
    ) == (
        "other/project",
        9,
    )


def test_session_head_takes_the_last_sha_from_the_round_line(replay_module, tmp_path):
    write_session(
        tmp_path,
        "cycle",
        "owner-repo-1",
        report="Basis: review-checklist.md\nRound: head moved a1b2c3d4 to e5f6a7b8\n",
    )

    assert replay_module.session_head(tmp_path / "cycle", "owner-repo-1") == "e5f6a7b8"


def test_session_head_prefers_a_verified_execution_head(replay_module, tmp_path):
    write_session(
        tmp_path,
        "cycle",
        "owner-repo-1",
        report=(
            "Basis: review-checklist.md\n"
            "Round: head 08e7fa655 adds 649e8fe28\n"
            "Verified by execution:\n"
            "- `make test` at 08e7fa655: exit 0\n"
        ),
    )

    assert replay_module.session_head(tmp_path / "cycle", "owner-repo-1") == "08e7fa655"


def test_discover_sessions_keeps_only_complete_artefacts_and_limit(
    replay_module, tmp_path
):
    older = write_session(tmp_path, "old", "owner-repo-1")
    newer = write_session(tmp_path, "new", "owner-repo-2")
    incomplete = write_session(tmp_path, "bad", "owner-repo-3")
    (incomplete / "owner-repo-3.inline.json").unlink()
    for path in older.rglob("*"):
        if path.is_file():
            os.utime(path, (100, 100))
    for path in newer.rglob("*"):
        if path.is_file():
            os.utime(path, (200, 200))
    for path in incomplete.rglob("*"):
        if path.is_file():
            os.utime(path, (300, 300))

    sessions = replay_module.discover_sessions(tmp_path, 20)
    limited = replay_module.discover_sessions(tmp_path, 1)

    assert [item["pr"] for item in sessions] == [2, 1]
    assert [item["pr"] for item in limited] == [2]


def test_replay_reports_only_errors_the_changed_gate_adds(
    replay_module, tmp_path, capsys, monkeypatch
):
    write_session(tmp_path, "cycle", "owner-repo-1", report="Basis: x\n")
    old_gate = fake_gate(tmp_path / "old.py", errors=["already there"])
    new_gate = fake_gate(tmp_path / "new.py", errors=["already there", "new refusal"])
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay-review-gate.py",
            "--sessions-dir",
            str(tmp_path),
            "--old-gate",
            str(old_gate),
            "--new-gate",
            str(new_gate),
        ],
    )

    assert replay_module.main() == 0
    out = capsys.readouterr().out

    assert "owner/repo#1: 1 added error(s) in 1/1 session(s)" in out
    assert "new refusal" in out
    assert "already there" not in out


def test_replay_json_aggregates_sessions_per_pull_request(
    replay_module, tmp_path, capsys, monkeypatch
):
    write_session(tmp_path, "a", "owner-repo-1", report="Basis: x\n")
    write_session(tmp_path, "b", "owner-repo-1", report="Basis: x\n")
    old_gate = fake_gate(tmp_path / "old.py", errors=[])
    new_gate = fake_gate(tmp_path / "new.py", errors=["new refusal"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay-review-gate.py",
            "--sessions-dir",
            str(tmp_path),
            "--old-gate",
            str(old_gate),
            "--new-gate",
            str(new_gate),
            "--json",
        ],
    )

    assert replay_module.main() == 0
    data = json.loads(capsys.readouterr().out)

    assert data["owner/repo#1"]["sessions"] == 2
    assert data["owner/repo#1"]["failing_sessions"] == 2
    assert data["owner/repo#1"]["errors"] == {"new refusal": 2}


def test_replay_strips_the_post_flag_from_the_gate_environment(
    replay_module, tmp_path, capsys, monkeypatch
):
    write_session(tmp_path, "cycle", "owner-repo-1", report="Basis: x\n")
    old_gate = fake_gate(tmp_path / "old.py", errors=[])
    new_gate = fake_gate(tmp_path / "new.py", errors=[], env_name="REVIEW_BOT_POST")
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay-review-gate.py",
            "--sessions-dir",
            str(tmp_path),
            "--old-gate",
            str(old_gate),
            "--new-gate",
            str(new_gate),
        ],
    )

    replay_module.main()

    assert "REVIEW_BOT_POST leaked into gate" not in capsys.readouterr().out
