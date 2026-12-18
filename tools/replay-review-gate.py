#!/usr/bin/env python3
"""Replay stored review sessions through two gate versions and report added errors.

Read-only: the gate is run without posting and REVIEW_BOT_POST is removed from its environment.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ARTIFACTS = (
    "md",
    "report.md",
    "evidence.log",
    "threads.json",
    "replies.json",
    "inline.json",
)
HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
PR_URL = re.compile(r"https?://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def parse_slug(slug):
    left, pr = slug.rsplit("-", 1)
    if not pr.isdigit():
        raise ValueError(f"session slug has no pull request number: {slug}")
    owner, repo = left.split("-", 1)
    return f"{owner}/{repo}", int(pr)


def session_identity(slug, directory):
    for pattern in (f"{slug}.log", f"{slug}.*"):
        for candidate in sorted(directory.glob(pattern)):
            if not candidate.is_file() or candidate.suffix not in (
                ".log",
                ".json",
                ".md",
            ):
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            match = PR_URL.search(text)
            if match:
                return match.group(1), int(match.group(2))
    return parse_slug(slug)


def session_event(directory, slug):
    gate_json = directory / f"{slug}.gate.json"
    if gate_json.exists():
        try:
            event = json.loads(gate_json.read_text(encoding="utf-8")).get("event")
        except (OSError, json.JSONDecodeError):
            event = None
        if event in ("COMMENT", "APPROVE", "REQUEST_CHANGES"):
            return event
    return "COMMENT"


def session_head(directory, slug):
    report = directory / f"{slug}.report.md"
    text = report.read_text(encoding="utf-8", errors="replace")
    verified = re.findall(
        r"(?m)^-\s+`[^`]+`\s+at\s+([0-9a-f]{7,40}):\s+exit 0\s*$", text
    )
    if verified:
        return verified[-1]
    for line in text.splitlines():
        if not line.startswith("Round:"):
            continue
        for pattern in (
            r"head moved .*? to ([0-9a-f]{7,40})\b",
            r"(?:first review (?:of|on) head|first review of|re-review at|head)\s+"
            r"([0-9a-f]{7,40})\b",
        ):
            match = re.search(pattern, line)
            if match:
                return match.group(1)
        heads = HEX.findall(line)
        if heads:
            return heads[-1]
    return ""


def discover_sessions(root, limit):
    root = Path(root)
    sessions = []
    for report in root.glob("*/*.report.md"):
        slug = report.name[: -len(".report.md")]
        directory = report.parent
        paths = {name: directory / f"{slug}.{name}" for name in ARTIFACTS}
        if not all(path.is_file() for path in paths.values()):
            continue
        mtime = max(path.stat().st_mtime for path in paths.values())
        repo, pr = session_identity(slug, directory)
        sessions.append(
            {
                "slug": slug,
                "repo": repo,
                "pr": pr,
                "directory": directory,
                "paths": paths,
                "event": session_event(directory, slug),
                "head": session_head(directory, slug),
                "mtime": mtime,
            }
        )
    sessions.sort(
        key=lambda item: (item["mtime"], str(item["directory"])), reverse=True
    )
    return sessions[:limit]


def gate_command(gate, session):
    paths = session["paths"]
    cmd = [
        sys.executable,
        str(gate),
        "--repo",
        session["repo"],
        "--pr",
        str(session["pr"]),
        "--event",
        session["event"],
        "--scan-injection",
        "--strict-evidence",
        "--draft",
        str(paths["md"]),
        "--report",
        str(paths["report.md"]),
        "--threads",
        str(paths["threads.json"]),
        "--replies",
        str(paths["replies.json"]),
        "--inline",
        str(paths["inline.json"]),
        "--evidence",
        str(paths["evidence.log"]),
        "--json",
    ]
    if session["head"]:
        cmd += ["--head", session["head"]]
    return cmd


def run_gate(gate, session):
    env = os.environ.copy()
    env.pop("REVIEW_BOT_POST", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        gate_command(gate, session),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        detail = (result.stderr or result.stdout).strip()[:300]
        raise RuntimeError(f"gate produced no JSON: {detail}") from exc
    return data


def added_errors(old_result, new_result):
    old = set(old_result.get("errors") or [])
    return [error for error in (new_result.get("errors") or []) if error not in old]


def replay(old_gate, new_gate, sessions):
    per_pr = {}
    for session in sessions:
        old_result = run_gate(old_gate, session)
        new_result = run_gate(new_gate, session)
        added = added_errors(old_result, new_result)
        key = f"{session['repo']}#{session['pr']}"
        entry = per_pr.setdefault(
            key,
            {"sessions": 0, "failing_sessions": 0, "errors": Counter()},
        )
        entry["sessions"] += 1
        if added:
            entry["failing_sessions"] += 1
            entry["errors"].update(added)
    return per_pr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions-dir", default="/var/tmp/review-bot")
    ap.add_argument("--old-gate", required=True)
    ap.add_argument("--new-gate", required=True)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    sessions = discover_sessions(args.sessions_dir, args.limit)
    per_pr = replay(args.old_gate, args.new_gate, sessions)
    if args.json:
        print(
            json.dumps(
                {
                    key: {
                        **value,
                        "errors": dict(value["errors"]),
                    }
                    for key, value in sorted(per_pr.items())
                },
                indent=2,
            )
        )
        return 0

    for key, value in sorted(per_pr.items()):
        print(
            f"{key}: {len(value['errors'])} added error(s) in "
            f"{value['failing_sessions']}/{value['sessions']} session(s)"
        )
        for error in value["errors"]:
            print(f"  - {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
