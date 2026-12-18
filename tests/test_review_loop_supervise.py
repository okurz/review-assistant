"""Tests for review-loop-supervise: runner selection, dry-run passthrough and heartbeat."""

import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "review-loop-supervise"
FAKE_BATCH = """#!/bin/sh
printf '%s\\n' "$@" > "$ARGS_FILE"
exec sleep 30
"""


@pytest.fixture
def supervisor_env(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    batch = fake_bin / "review-bot-batch"
    batch.write_text(FAKE_BATCH, encoding="utf-8")
    batch.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    args_file = tmp_path / "args"
    heartbeat = tmp_path / "heartbeat"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}:{env['PATH']}",
            "HOME": str(home),
            "REVIEW_LOOP_SHARDS": "1",
            "REVIEW_LOOP_PIDFILE": str(tmp_path / "slice.pid"),
            "REVIEW_LOOP_LOG": str(tmp_path / "cycle.log"),
            "REVIEW_LOOP_HEARTBEAT": str(heartbeat),
            "REVIEW_LOOP_RUNNER": "bwrap",
            "REVIEW_LOOP_MODEL": "test-model",
            "REVIEW_LOOP_DRY_RUN": "1",
            "ARGS_FILE": str(args_file),
        }
    )
    return env, args_file, heartbeat


def wait_for_file(path, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return path.read_text(encoding="utf-8").splitlines()
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {path}")


def test_supervisor_forwards_runner_model_dry_run_and_touches_heartbeat(supervisor_env):
    env, args_file, heartbeat = supervisor_env
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "0"],
        env=env,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        args = wait_for_file(args_file)
        assert "--runner" in args
        assert args[args.index("--runner") + 1] == "bwrap"
        assert "--model" in args
        assert args[args.index("--model") + 1] == "test-model"
        assert "--dry-run" in args
        assert heartbeat.exists()
        assert heartbeat.stat().st_mtime <= time.time()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
            proc.wait(timeout=10)
