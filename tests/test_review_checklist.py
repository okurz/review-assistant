"""tests for the checklist sections that commands/review-as-bot.md selects by name."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_sections_the_command_names_exist_in_the_checklist() -> None:
    command = (ROOT / "commands" / "review-as-bot.md").read_text(encoding="utf-8")
    checklist = (ROOT / "review-checklist.md").read_text(encoding="utf-8")

    named = re.findall(r'checklist\s+section\s+"([^"]+)"', command)

    assert named == ["openQA: CI gates and packaging", "Author only (pre-push)"]
    assert set(named) <= set(re.findall(r"^## (.+)$", checklist, re.MULTILINE))
