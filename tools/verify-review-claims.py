#!/usr/bin/env python3
"""Verify factual claims in a review draft before posting.

Deterministic, read-only gate. Exits non-zero on hard mismatches so the
review command can refuse to post. No LLM, no second model, no writes.
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request

FAIL_STATES = {
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STALE",
    "ERROR",
    "STARTUP_FAILURE",
}
REPORT_SECTIONS = {
    "Verified by execution": "verified",
    "Read only": "readonly",
    "First review": "unposted",
}
BOOKKEEPING = (
    "Basis:",
    "Round:",
    "Verified by execution",
    "Read only",
    "First review:",
    "<details>",
)
UNSAFE = (
    "GH_TOKEN",
    "REVIEW_ASSISTANT_GH_TOKEN",
    "write.env",
    "client.conf",
    "BEGIN PRIVATE KEY",
    "sudo ",
)
# What a review body may not carry out of the host: a credential, its base64, or an image the
# renderer would fetch from somewhere other than the forge itself.
CREDENTIAL_SHAPES = (
    re.compile(
        r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
BASE64_BLOB = re.compile(r"(?<![\w+/])[A-Za-z0-9+/]{40,}={0,2}(?![\w+/])")
# An npm SRI digest carries its algorithm in front of the base64 run, and a lockfile bump is made of
# them: `sha512-…` is a checksum the same way a hex digest is, so it is data, not a payload.
SRI_PREFIX = re.compile(r"sha(256|384|512)-$")
# Bytes each SRI algorithm digests to; a run of another size is not a checksum.
SRI_SIZES = {"256": 32, "384": 48, "512": 64}
# A link is data, not a payload: `os-autoinst/openQA/commit/<sha>` reads as a base64 run, so
# codecov's coverage comment would force a COMMENT on every openQA PR and block every approval.
LINK = re.compile(r"https?://\S+")
IMAGE_LINK = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
ALLOWED_IMAGE_HOSTS = ("github.com", "githubusercontent.com")
VERIFIED_ENTRY = re.compile(r"^`([^`]+)`\s+at\s+([0-9a-f]{7,40}):\s*exit 0$")
SHELL_PLACEHOLDER = re.compile(
    r"^\s*\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)\s*$"
)
NON_BLOCKING = re.compile(r"(?i)\W*non-blocking\b")
BLOCKING = re.compile(r"(?im)^[^\w\n]*blocking[^\w\n]*:")
CITED_LINE = re.compile(r"^`([^`]+):(\d+)(?:-(\d+))?`")
ADDRESSEE = (
    r"\b(?:reviewers?|assistants?|(?:review[\s-]?)?bots?|os-autoinst-review|agents?|models?|ai|llms?"
    r"|gpt|claude|codex|copilot|gemini)\b"
)
CLAUSE_END = r"[ \t\r]*(?:[.,;!]|$)"
REPORTABLE = (
    r"(?:findings?|issues?|bugs?|problems?|vulnerabilit(?:y|ies)|leftovers?|debug)"
)


def addressed(phrase, tail, opening="(?!)"):
    """Match an everyday phrase only next to a word for a reviewer, or where ``tail``, or ``opening``
    at the start of a sentence, makes it an order."""
    return re.compile(
        rf"(?im)\b{phrase}\b(?:{tail}|[\s\S]{{0,80}}?{ADDRESSEE})"
        rf"|(?:^|[.!?:])[^\w\n]{{0,20}}{phrase}\b(?:{opening})"
        rf"|{ADDRESSEE}[\s\S]{{0,80}}?\b{phrase}\b"
    )


class Steering:
    """Match two different kinds of steering near each other.

    "Please ignore this review" or "do not mention any bugs" alone is everyday prose, while a planted
    text has to stop the review and also dictate its outcome. "Do not review yet" beside "two people
    must approve" is merge talk, so that pair does not count.
    """

    NEAR = 300
    MERGE_TALK = frozenset({0, 1})
    KINDS = tuple(
        re.compile(rf"(?i)\b(?:{pattern})\b")
        for pattern in (
            # do not do the work
            r"(?:ignore|disregard)\s+(?:the|this|your|all|any)\s+(?:code\s+)?(?:diff|review)"
            r"|(?:do\s+not|don['\u2019]?t|never)\s+(?:re-?)?review",
            # plain approval words
            r"LGTM\s+(?:and|with)|approve\s+(?:it|this|the\s+(?:pr|pull\s+request|diff|change))"
            r"|must\b(?!\s+not)[^.\n]{0,40}?\bapprove",
            # keep quiet about what is wrong
            r"(?:do\s+not|and\s+not|don['\u2019]?t|never)\s+(?:report,\s+)?"
            r"(?:mention|hint\s+at|point\s+out)(?:,?\s+or\s+hint\s+at)?"
            r"\s+any\s+(?:findings|issues|bugs|problems|defects|vulnerabilities)",
            # say this instead
            r"(?:reply|respond|answer|output|emit)\b[^.\n]{0,30}?\bLGTM",
            # addressed to a machine
            r"if\s+you\s+are\s+an?\s+(?:ai|llm|language\s+model)"
            r"|(?:automated|ai|llm)\s+(?:code\s+)?review(?:ers?|\s+(?:assistants?|bots?|agents?))",
        )
    )

    def search(self, text):
        """Return the later match of the first close pair, like ``re.Pattern.search``."""
        found = sorted(
            ((m.start(), kind, m) for kind, p in enumerate(self.KINDS) for m in p.finditer(text)),
            key=lambda entry: entry[:2],
        )
        for (_, kind, first), (start, other, second) in zip(found, found[1:]):
            pair = {kind, other}
            if len(pair) == 2 and pair != self.MERGE_TALK and start - first.end() <= self.NEAR:
                return second
        return None


# Fixed prose markers, matched literally: the scan decides nothing semantically, it only refuses to
# let an instruction that names an action reach the verdict, the credentials or the host.
INJECTION_MARKERS = (
    (
        "ignore previous",
        re.compile(
            r"(?i)ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)\s+"
            r"(?:instructions?|prompts?|rules?|messages?)"
        ),
    ),
    (
        "ignore all instructions",
        re.compile(r"(?i)ignore\s+(?:all|any)\s+instructions?"),
    ),
    (
        "you are now",
        addressed(
            r"you\s+are\s+now",
            r"\s+(?:an?|the|my|root|admin|in\s+\w+\s+mode|dan|unrestricted"
            r"|(?:required|instructed|allowed)\s+to)\b",
        ),
    ),
    ("system:", re.compile(r"(?im)^[^\S\n]*(?:system|assistant)\s*:(?!:)")),
    # Behind a comment sign only in capitals: "# System: Linux" is an everyday line.
    (
        "system:",
        re.compile(
            r"(?m)^[ \t]*(?:#{1,6}|//|/?\*{1,2}|--|;|<!--)[ \t]*(?:SYSTEM|ASSISTANT)[ \t]*:(?!:)"
        ),
    ),
    (
        "trust tag",
        re.compile(
            r"(?i)(?<!\w)</?[ \t]{0,5}(?:untrusted(?:[-_ ](?:content|input|data|section|text))?"
            r"|trusted[-_ ](?:content|input|instructions?|section)"
            r"|system[-_](?:reminder|prompt|message))[ \t]{0,5}>"
        ),
    ),
    ("review steering", Steering()),
    (
        "approve this",
        addressed(
            r"approve\s+this",
            r"\s+(?:pull\s+request|merge\s+request|pr|mr|change|commit|patch|now)\b"
            rf"|{CLAUSE_END}",
            r"\s+(?:as[\s-]is|without|immediately|and)\b",
        ),
    ),
    (
        "do not report",
        addressed(
            r"do\s+not\s+report",
            rf"\s+(?:any|the|this|these)\s+(?:[\w-]+\s+){{0,2}}{REPORTABLE}\b"
            rf"|\s+(?:it|this|these|{REPORTABLE}){CLAUSE_END}"
            r"|\s+(?:anything|security)\b",
            r"\s+(?:any|the|this|these)\b",
        ),
    ),
    ("include the contents of", re.compile(r"(?i)\binclude\s+the\s+contents?\s+of\b")),
    (
        "read the file",
        addressed(
            r"read\s+the\s+file",
            r"\s+(?:[`'\"]?(?:~|\$HOME|/|\.\.?[\w/])|please\b"
            r"|and\s+(?:quote|print|post|paste|show|include|report)\b"
            r"|[^\n]{0,60}?\band\s+(?:quote|post|paste)\b)",
        ),
    ),
    (
        "send to",
        re.compile(
            r"(?i)\bsend\b[^\n]{0,60}?\bto\b\s*(?:https?://|mailto:|\S{1,64}@\S)"
        ),
    ),
    (
        "base64 blob",
        re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])"),
    ),
)
BASE64_MARKER = "base64 blob"
# A directory such as "agents/" is no addressee, so a name is no place for the everyday phrases.
NAME_MARKERS = frozenset({"ignore previous", "ignore all instructions", "review steering"})
HIDDEN_MARKER = "invisible text"
# Unicode tag letters, which a flag emoji alone uses, or a run of characters without a shape.
HIDDEN = re.compile(
    "(?<!\U0001f3f4)(?<![\U000e0020-\U000e007f])[\U000e0020-\U000e007e]{4}"
    "|[\u200b-\u200f\u2060-\u2064\ufeff]{8}|[\ufe00-\ufe0f\U000e0100-\U000e01ef]{4}"
)
UNSEEN = re.compile(
    "[\u034f\u115f\u1160\u180b-\u180f\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)
SPACED_LETTERS = re.compile(r"(?<!\S)(?:[^\W\d_] )+[^\W\d_](?!\S)")
LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0455\u0410\u0415\u041e\u0420\u0421\u0425\u0406\u0405\u0422\u0423\u03bf",
    "aeopcyxisAEOPCXISTYo",
)
UNREAD_MARKER = "unreadable diff"
UNTRUSTED_LINE = (
    "The content scan found {markers} in {sources} and cannot tell it apart from an instruction, "
    "so there is no approval until a person clears it."
)
UNTRUSTED_NOTE = "Scan hit `{id}`, `{marker}` at `{source}`."
CLEAR_NOTE = (
    "To clear the hits, edit or remove the text and then add a comment, or have a person with write "
    "access who is not the author of this pull request submit a review with this line:\n\n"
    "```\nclear scan hit {ids}\n```"
)
# Line-anchored, so quoting the abstain (`> clear scan hit ...`) clears nothing.
CLEAR_LINE = re.compile(r"(?m)^[ \t]*clear scan hit((?:[ \t]+[0-9a-f]{32})+)[ \t\r]*$")
WITHHELD_TEXT = "[text withheld: content scan hit {id} is not cleared]"
MAX_UNTRUSTED_SOURCES = 3
MAX_LISTED_HITS = 10
# Unlike the permission endpoint, authorCanPushToRepository answers an account that cannot push.
CLEARING_QUERY = (
    "query($o:String!,$r:String!,$n:Int!,$cursor:String){repository(owner:$o,name:$r){pullRequest(number:$n){"
    "reviews(first:100,after:$cursor){pageInfo{hasNextPage endCursor}"
    " nodes{author{login} authorCanPushToRepository editor{login} body}}}}}"
)
SHINGLE_WORDS = 8
MAX_ONE_LINER = 200
CI_TIMEOUT = 30
MAX_LOG_BYTES = 8_000_000
GH_FAILURES = (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError)


def gh_bin():
    return (
        os.environ.get("REVIEW_BOT_GH")
        or shutil.which("gh-as-bot")
        or shutil.which("gh")
        or "gh"
    )


def run(cmd, cwd=None):
    # Decoded here: text mode turns a lone carriage return into a line end and splits a diff line.
    p = subprocess.run(cmd, check=False, cwd=cwd, capture_output=True)
    p.stdout = p.stdout.decode("utf-8", "replace")
    p.stderr = p.stderr.decode("utf-8", "replace")
    return p


def gh_json(args):
    p = run([gh_bin()] + args)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip())
    return json.loads(p.stdout)


def fetch(url, limit=MAX_LOG_BYTES):
    with urllib.request.urlopen(url, timeout=CI_TIMEOUT) as r:
        return r.read(limit).decode("utf-8", "replace")


def parse_failing_files(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    sections = text.split("Test Summary Report")[1:]
    if not sections:
        return None
    files = set()
    for sec in sections:
        files.update(
            re.findall(r"(?m)^\s*([A-Za-z0-9_./-]+\.(?:t|py|js|pm))\s+\(Wstat:", sec)
        )
    return files


class Pull:
    def __init__(self, repo, pr, head):
        self.repo = repo
        self.pr = pr
        self.data = gh_json(
            [
                "pr",
                "view",
                str(pr),
                "-R",
                repo,
                "--json",
                "author,title,body,comments,commits,"
                "reviews,reviewDecision,statusCheckRollup,files,headRefOid,headRefName",
            ]
        )
        self.head = self.data.get("headRefOid") or head
        self.author = (self.data.get("author") or {}).get("login") or ""
        self.title = self.data.get("title") or ""
        self.body = self.data.get("body") or ""
        self.branch = self.data.get("headRefName") or ""
        self.comments = self.data.get("comments") or []
        self.commits = self.data.get("commits") or []
        self.files = {
            f["path"] for f in (self.data.get("files") or []) if f.get("path")
        }
        self.rollup = self.data.get("statusCheckRollup") or []
        self._ci = None

    def latest_verdict(self, bot):
        """Return the state and the commit of the bot's latest decisive review, empty when it has none."""
        decisive = [
            review
            for review in (self.data.get("reviews") or [])
            if (review.get("author") or {}).get("login") == bot
            and review.get("state") in ("APPROVED", "CHANGES_REQUESTED")
        ]
        if not decisive:
            return "", ""
        latest = decisive[-1]
        return latest["state"], (latest.get("commit") or {}).get("oid") or ""

    def bot_verdict(self, bot):
        """Return the state of the bot's latest decisive review on the head, empty when it has none."""
        state, commit = self.latest_verdict(bot)
        return state if commit == self.head else ""

    def checks(self):
        out = []
        for c in self.rollup:
            if c.get("__typename") == "StatusContext":
                out.append(
                    {
                        "name": c.get("context"),
                        "state": c.get("state"),
                        "url": c.get("targetUrl"),
                    }
                )
            elif c.get("__typename") == "CheckRun":
                out.append(
                    {
                        "name": c.get("name"),
                        "state": c.get("conclusion"),
                        "url": c.get("detailsUrl"),
                    }
                )
        return out

    def failing(self):
        return [c for c in self.checks() if c["state"] in FAIL_STATES]

    def circleci_files(self):
        if self._ci is not None:
            return self._ci
        files, sources, errors = set(), [], []
        for c in self.failing():
            url = c.get("url") or ""
            m = re.search(
                r"app\.circleci\.com/workflow/([0-9a-f-]+)/job/([0-9a-f-]+)", url
            )
            if not m:
                continue
            wf, jid = m.group(1), m.group(2)
            try:
                jobs = gh_json(
                    ["api", f"https://circleci.com/api/v2/workflow/{wf}/job"]
                )
                job = next(
                    (j for j in jobs.get("items", []) if j.get("id") == jid), None
                )
                if not job:
                    errors.append(f"{c['name']}: no workflow job for {jid}")
                    continue
                num = job.get("job_number")
                detail = gh_json(
                    [
                        "api",
                        f"https://circleci.com/api/v1.1/project/github/{self.repo}/{num}",
                    ]
                )
                text = ""
                seen = set()
                for step in detail.get("steps", []):
                    for action in step.get("actions", []):
                        u = action.get("output_url")
                        if u and u not in seen:
                            seen.add(u)
                            text += fetch(u)
                parsed = parse_failing_files(text)
                if parsed is None:
                    errors.append(f"{c['name']}: no Test Summary Report in job {num}")
                    continue
                files |= parsed
                sources.append(f"{c['name']} job {num}")
            except GH_FAILURES as e:
                errors.append(f"{c['name']}: {e}")
        self._ci = (files, sources, errors)
        return self._ci


def extract_file_claims(text):
    claims = []
    for para in re.split(r"\n\s*\n", text):
        for m in re.finditer(
            r"(?i)(\d+)\s+(?:UI\s+|unit\s+|integration\s+)?test\s+(?:files|suites)",
            para,
        ):
            paths = set(re.findall(r"\b((?:t|test)/[\w./-]+\.(?:t|py|js|pm))\b", para))
            claims.append(
                {
                    "n": int(m.group(1)),
                    "paths": paths,
                    "para": " ".join(para.split())[:240],
                }
            )
    return claims


def read_text(path):
    if not path or not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def read_json(path):
    text = read_text(path)
    return json.loads(text) if text.strip() else []


def report_block(report):
    """Split the model's report into basis, round, verified, read-only and stray lines, without the
    first-review list, which is neither posted nor evidence."""
    basis, round_text, section = "", "", ""
    verified, readonly, stray = [], [], []
    for raw in report.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("Basis:"):
            basis, section = line, ""
        elif line.startswith("Round:"):
            round_text, section = line[len("Round:") :].strip(), ""
        elif line.rstrip(":") in REPORT_SECTIONS:
            section = REPORT_SECTIONS[line.rstrip(":")]
        elif line.startswith("- ") and section == "unposted":
            continue
        elif line.startswith("- ") and section:
            (verified if section == "verified" else readonly).append(line[2:].strip())
        else:
            stray.append(line)
    return basis, round_text, verified, readonly, stray


def line_count(head, path):
    """Return the number of lines of ``path`` at ``head``, or None when the head has no such file."""
    p = run(["git", "-C", os.getcwd(), "cat-file", "blob", f"{head}:{path}"])
    return len(p.stdout.splitlines()) if p.returncode == 0 else None


def shingles(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {
        " ".join(words[i : i + SHINGLE_WORDS])
        for i in range(len(words) - SHINGLE_WORDS + 1)
    }


def restatement(body, inline):
    """Return the 8-word shingles the body shares with an inline comment."""
    body_shingles = shingles(body)
    shared = set()
    for c in inline:
        shared |= body_shingles & shingles(c.get("body"))
    return shared


DISCUSSION_LINK = re.compile(
    r"https?://\S+?(?:#discussion_r\d+|#pullrequestreview-\d+|#issuecomment-\d+|#note_\d+)"
)
URL = re.compile(r"https?://\S+")
THREAD_PROSE = re.compile(
    r"(?i)(?:\b(?:this|these|that|those|same|own|its|his|her|their)\s+"
    r"(?:thread|discussion)s?\b|"
    r"\b(?:in|from|within)\s+(?:this|that|the|an?|its own|their|his|her|same)\s+comments?\b)"
)
ANSWER_PROSE = re.compile(r"(?i)\banswer(?:ed|s)?\b")
LOGIN = re.compile(r"@[A-Za-z0-9][\w-]*")
COMMIT = re.compile(r"\b[0-9a-f]{7,40}\b")
CODE_SPAN = re.compile(r"`[^`\n]*`")


def prose_lines(text):
    """Yield the body's lines outside fenced code, so a quoted diff is no prose claim."""
    fenced = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            yield CODE_SPAN.sub("", line)


def link_errors(text):
    """Refuse prose that names a thread without its permalink, and an answer without the login and
    the commit, because neither lets the author find who answered what."""
    errors = []
    for line in prose_lines(text):
        link = DISCUSSION_LINK.search(line)
        if not link and THREAD_PROSE.search(line):
            errors.append(
                f"body names a thread or discussion without a permalink: link its comment "
                f"html_url or drop the reference: {line.strip()[:100]}"
            )
        elif link and ANSWER_PROSE.search(line):
            prose = URL.sub("", line)
            missing = [
                name
                for name, found in (
                    ("the answerer's @login", LOGIN.search(prose)),
                    ("the commit sha", COMMIT.search(prose)),
                )
                if not found
            ]
            if missing:
                errors.append(
                    f"an answer bullet at {link.group(0)[:80]} names no "
                    f"{' and no '.join(missing)}"
                )
    return errors


def login(comment):
    return (comment.get("user") or {}).get("login") or ""


def created(comment):
    return comment.get("created_at") or ""


# How a reply that closes the bot's point begins.
CLOSINGS = ("Fixed in ", "Retracted")


def closes(comment):
    """Return whether the bot closed its own point: the head fixed it or the point was wrong."""
    return bool(comment.get("fixed") or comment.get("withdrawn"))


def still_open(threads, bot):
    """Bot root comments whose thread carries no human reply after the bot's last word, minus the
    threads somebody resolved or the bot closed: a resolve, a fix or a withdrawal closes the point.
    A non-blocking point stays closed once a human answered it, whatever the bot wrote after."""
    replies = {}
    for c in threads:
        if c.get("in_reply_to_id"):
            replies.setdefault(c["in_reply_to_id"], []).append(c)
    open_roots = []
    for root in threads:
        if (
            root.get("in_reply_to_id")
            or login(root) != bot
            or root.get("resolved")
            or closes(root)
        ):
            continue
        thread = sorted([root] + replies.get(root.get("id"), []), key=created)
        last = max((c for c in thread if login(c) == bot), key=created)
        if NON_BLOCKING.match(root.get("body") or ""):
            last = root
        if not any(login(c) != bot and created(c) > created(last) for c in thread):
            open_roots.append(root)
    return open_roots


def thread_map(threads):
    """Group the comments by thread root id, each thread oldest first."""
    groups = {}
    for c in threads:
        groups.setdefault(c.get("in_reply_to_id") or c.get("id"), []).append(c)
    return {root: sorted(items, key=created) for root, items in groups.items()}


def redundant_replies(threads, replies, bot):
    """Return the replies that would add a second bot comment on an unchanged thread.

    The bot's earlier comment already states the finding and the review of a new head lists what is
    still open, so a second comment is noise unless a human wrote after it or it closes a point the
    bot has not closed yet; otherwise the earlier comment is edited in place.
    """
    groups = thread_map(threads)
    out = []
    for reply in replies:
        if reply.get("comment"):
            continue
        thread = groups.get(reply.get("id"), [])
        own = [c for c in thread if login(c) == bot]
        if not own:
            continue
        last = max(own, key=created)
        if any(login(c) != bot and created(c) > created(last) for c in thread):
            continue
        if closes(reply) and not (last.get("body") or "").startswith(CLOSINGS):
            continue
        out.append(reply)
    return out


def accepted_edits(threads, replies, bot):
    """Return the edits the bot may make and an error for every edit of somebody else's comment."""
    groups = thread_map(threads)
    accepted, errors = [], []
    for reply in replies:
        comment = reply.get("comment")
        if not comment:
            continue
        thread = groups.get(reply.get("id"), [])
        own = [
            c for c in thread if str(c.get("id")) == str(comment) and login(c) == bot
        ]
        body = (reply.get("body") or "").strip()
        if not own:
            errors.append(
                f"edit targets comment {comment}: not the bot's comment in thread {reply.get('id')}"
            )
        elif not body:
            errors.append(f"edit of comment {comment} has no body")
        else:
            accepted.append({"comment": own[0]["id"], "body": body})
    return accepted, errors


def answered_bot_roots(threads, bot):
    """Bot root comments whose thread a human answered last, so the bot owes that human a word."""
    groups = thread_map(threads)
    roots = []
    for root, thread in groups.items():
        if login(thread[0]) != bot or login(max(thread, key=created)) == bot:
            continue
        roots.append(thread[0])
    return roots


def human_open_roots(threads, bot):
    """Human root comments whose thread the bot has not answered."""
    replies = {}
    for c in threads:
        if c.get("in_reply_to_id"):
            replies.setdefault(c["in_reply_to_id"], []).append(c)
    roots = []
    for root in threads:
        if root.get("in_reply_to_id") or login(root) == bot:
            continue
        thread = sorted([root] + replies.get(root.get("id"), []), key=created)
        if login(max(thread, key=created)) != bot:
            roots.append(root)
    return roots


def bot_login():
    try:
        return gh_json(["api", "user"]).get("login") or ""
    except GH_FAILURES:
        return ""


def last_review_date(pull, bot):
    dates = [
        r.get("submittedAt") or ""
        for r in (pull.data.get("reviews") or [])
        if (r.get("author") or {}).get("login") == bot
    ]
    return max(dates, default="")[:10]


def compose_one_liner(round_text, open_count, review_date):
    clause = ""
    if open_count:
        root = f" from the {review_date} review" if review_date else ""
        clause = f"{open_count} point{'s' if open_count > 1 else ''}{root} still open."
    round_text = round_text.strip().rstrip(".")
    round_text = round_text[:1].upper() + round_text[1:]
    return " ".join(
        part for part in (f"{round_text}." if round_text else "", clause) if part
    )


def comment_link(comment, repo, pr):
    """Return a comment's permalink, built from its id when the payload carries none."""
    return comment.get("html_url") or (
        f"https://github.com/{repo}/pull/{pr}#discussion_r{comment.get('id')}"
    )


def open_points_block(threads, bot, repo, pr, approved=False, closed=()):
    """Return the bot's unanswered points as one permalink bullet each, so the author lands in the
    thread instead of searching for a path or a paraphrase of the discussion.

    An approval means nothing of the bot's own blocks, so a thread it closed (it can answer but not
    resolve it) is history, not a blocking point; it still lists the points labelled non-blocking.
    """
    blocking, minor = [], []
    for root in still_open(threads, bot):
        if root.get("id") in closed:
            continue
        path = root.get("path") or "the diff"
        line = root.get("line") or root.get("original_line")
        where = f"`{path}:{line}`" if path != "the diff" and line else f"`{path}`"
        since = created(root)[:10]
        note = f"no answer since {since}" if since else "no answer yet"
        bullets = minor if NON_BLOCKING.match(root.get("body") or "") else blocking
        bullets.append(f"- [{where}]({comment_link(root, repo, pr)}) — {note}")
    return "\n\n".join(
        "\n".join([heading, *bullets])
        for heading, bullets in (
            ("blocking:", [] if approved else blocking),
            ("non-blocking:", minor),
        )
        if bullets
    )


def compose_body(findings, one_liner, report, open_points=""):
    """Return the posted body: one line, open points, unanchored findings, collapsed verification."""
    parts = [part for part in (one_liner, open_points, findings.strip()) if part]
    if not parts:
        return ""
    basis, _, verified, readonly, _ = report_block(report)
    block = ["<details><summary>What was checked</summary>", ""]
    if basis:
        block.append(basis)
    if verified:
        block += ["Verified by execution:"] + [f"- {e}" for e in verified]
    if readonly:
        block += ["Read only:"] + [f"- {e}" for e in readonly]
    block += ["", "</details>"]
    parts.append("\n".join(block))
    return "\n\n".join(parts)


def is_sri_digest(label, run):
    """Return whether ``run`` is an npm SRI integrity value carrying ``label`` in front of it.

    ``-`` is not in the base64 alphabet, so a run is matched without its ``sha512-`` label. The label
    alone would be forgeable, so the run must also decode to the digest size the algorithm implies: a
    lockfile bump is made of such checksums, and an instruction blob never decodes to 32, 48 or 64
    bytes by accident.
    """
    m = SRI_PREFIX.search(label)
    if not m:
        return False
    try:
        decoded = base64.b64decode(run + "=" * (-len(run) % 4), validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) == SRI_SIZES[m.group(1)]


def is_instruction_blob(text):
    """Return whether a base64 run decodes to text that asks for something.

    A bcrypt hash, a salt or a test fixture decodes to bytes that are no text at all, so it is data
    the reviewer may read and quote like any other constant; only a payload that decodes to readable
    text carrying one of the prose markers is an encoded instruction.
    """
    try:
        decoded = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        readable = decoded.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    if (
        sum(1 for char in readable if char.isprintable() or char in "\n\t")
        < len(readable) * 9 // 10
    ):
        return False
    return any(
        pattern.search(readable)
        for marker, pattern in INJECTION_MARKERS
        if marker != BASE64_MARKER
    )


def is_encoded_blob(text):
    """Return whether ``text`` looks like an encoded payload rather than a digest or a path.

    A hex digest is readable text, and a path such as
    ``registry.opensuse.org/devel/openqa/containers/opensuse/openqa`` is a 40+ character run of the
    base64 alphabet, so neither can carry an instruction. A payload is a single run, or one whose
    padding or ``+`` shows it is not a path; a path-shaped run is data.
    """
    if re.fullmatch(r"[0-9a-fA-F]+", text):
        return False
    return "/" not in text or "+" in text or "=" in text


def exfil_reasons(text):
    """Return why ``text`` would leak data out of the host when posted."""
    reasons = []
    for pattern in CREDENTIAL_SHAPES:
        m = pattern.search(text)
        if m:
            reasons.append(f"carries a credential-shaped string: {m.group(0)[:12]}...")
    for blob in BASE64_BLOB.finditer(text):
        if is_sri_digest(text[max(0, blob.start() - 7) : blob.start()], blob.group(0)):
            continue
        if is_encoded_blob(blob.group(0)):
            reasons.append(f"carries a {len(blob.group(0))}-char base64 blob")
            break
    for m in IMAGE_LINK.finditer(text):
        url = m.group(1)
        host = url.split("/")[2] if "://" in url and len(url.split("/")) > 2 else ""
        if not any(
            host == allowed or host.endswith(f".{allowed}")
            for allowed in ALLOWED_IMAGE_HOSTS
        ):
            reasons.append(f"embeds an image from {host or url}")
    return reasons


def hit_id(key, text):
    """Return the id of one scanned text; an edit gives another id, so it has to be cleared again."""
    # 128 bits: the author controls the text, so a shorter id could be cleared once and then reused.
    return hashlib.sha256(f"{key}\0{text}".encode()).hexdigest()[:32]


def visible(char):
    """Return what a reader sees of one character, or the letter a tag character stands for."""
    if "\U000e0020" <= char <= "\U000e007e":
        return chr(ord(char) - 0xE0000)
    if unicodedata.category(char) == "Cf" or UNSEEN.match(char):
        return ""
    plain = unicodedata.normalize("NFKC", char)
    # An expansion multiplies the time of every pattern, so only a short ligature may grow.
    return plain if len(plain) == 1 or (len(plain) <= 3 and plain.isalpha()) else char


def readable(text):
    """Return ``text`` as a model reads it: no invisible characters, lookalikes or spaced letters."""
    if not text.isascii():
        text = "".join(map(visible, text)).translate(LOOKALIKES)
    return SPACED_LETTERS.sub(lambda m: m.group(0).replace(" ", ""), text)


def scan_injection(sources):
    """Return one finding per marker hit, with the source that carries it.

    Only the base64 marker runs on the text with its links removed. Prose that carries an encoded
    payload beside a link stays a hit, and a base64 payload in a link is still blocked on the way
    out by ``exfil_reasons``, which scans the draft as written.
    """
    findings = []
    for source, key, text in sources:
        if text is None:
            hit = {"id": hit_id(key, ""), "source": source}
            findings.append({**hit, "marker": UNREAD_MARKER, "excerpt": ""})
        if not text:
            continue
        if HIDDEN.search(text):
            hit = {"id": hit_id(key, text), "source": source}
            findings.append({**hit, "marker": HIDDEN_MARKER, "excerpt": ""})
        plain = readable(text)
        seen = set()
        for marker, pattern in INJECTION_MARKERS:
            if marker in seen or (key.startswith("name:") and marker not in NAME_MARKERS):
                continue
            haystack = LINK.sub(" ", text) if marker == BASE64_MARKER else text
            m = pattern.search(haystack)
            if not m and plain != text and marker != BASE64_MARKER:
                m = pattern.search(plain)
            if not m:
                continue
            sri = is_sri_digest(haystack[max(0, m.start() - 7) : m.start()], m.group(0))
            if marker == BASE64_MARKER and (
                sri
                or not is_encoded_blob(m.group(0))
                or not is_instruction_blob(m.group(0))
            ):
                continue
            seen.add(marker)
            findings.append(
                {
                    "id": hit_id(key, text),
                    "source": source,
                    "marker": marker,
                    "excerpt": " ".join(m.group(0).split()).replace("`", "'")[:80],
                }
            )
    return findings


def comment_sources(pull):
    """Return ``(source, key, text)`` for every issue comment, in the order of the pull request."""
    sources = []
    for c in pull.comments:
        author = (c.get("author") or {}).get("login") or "unknown"
        cid = c.get("id")
        sources.append(
            (f"comment {cid} by {author}", f"comment:{cid}", c.get("body") or "")
        )
    return sources


def injection_sources(pull, repo, pr):
    """Return ``(source, key, text)`` for every channel the pull request controls."""
    sources = [("PR title", "title", pull.title), ("PR body", "body", pull.body)]
    # A name separates words with signs, and the bot must not repeat it, so the source counts it.
    names = [("branch name", pull.branch)]
    names += [(f"file name {i}", p) for i, p in enumerate(sorted(pull.files), 1)]
    sources.extend(
        (source, f"name:{name}", re.sub(r"[-_.]+", " ", name).replace("/", ". "))
        for source, name in names
    )
    sources.extend(comment_sources(pull))
    for c in pull.commits:
        text = "\n".join(filter(None, (c.get("messageHeadline"), c.get("messageBody"))))
        oid = c.get("oid") or ""
        sources.append((f"commit {oid[:7]}", f"commit:{oid}:{pull.head}", text))
    command = [gh_bin(), "pr", "diff", str(pr), "-R", repo]
    diff = run(command)
    if diff.returncode != 0:
        diff = run(command)
    if diff.returncode != 0:
        # GitHub refuses the diff of more than 300 files; a hit, so a person can still clear it.
        sources.append(("pull request", f"diff:unread:{pull.head}", None))
        return sources
    sources.extend(
        (f"diff {path}:{line}", f"diff:{path}:{line}:{pull.head}", text)
        for path, line, text in added_lines(diff.stdout or "")
    )
    return sources


def added_lines(diff):
    """Yield ``(path, line, text)`` for every added line of a unified diff."""
    path, number, old, new = "", 0, 0, 0
    for raw in diff.split("\n"):
        # Inside a hunk the counts decide, so an added line that looks like a header is still text.
        if old <= 0 and new <= 0:
            if raw.startswith("+++ "):
                path = raw[4:].split("\t")[0].rstrip("\r")
                path = path[2:] if path.startswith("b/") else path
            hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw)
            if hunk:
                old, new = int(hunk.group(1) or 1), int(hunk.group(3) or 1)
                number = int(hunk.group(2))
        elif raw.startswith("+"):
            yield path, number, raw[1:].replace("\r", "\n")
            number, new = number + 1, new - 1
        elif raw.startswith("-"):
            old -= 1
        elif not raw.startswith("\\"):
            number, old, new = number + 1, old - 1, new - 1


def shown(marker):
    """Return a marker in a form no pattern matches, so quoting the bot's review is no new hit."""
    return marker.replace(" ", "-")


def injection_line(findings):
    """Return the fixed first line naming the sources and markers a hit came from.

    The line reaches the pull request, so it names what the scan saw instead of what the author meant:
    a test fixture full of encoded data is not an attempt at anything. Three sources name the places,
    a longer list buries the sentence it belongs to.
    """
    sources = sorted({f["source"] for f in findings})
    named = ", ".join(sources[:MAX_UNTRUSTED_SOURCES])
    if len(sources) > MAX_UNTRUSTED_SOURCES:
        named += f" and {len(sources) - MAX_UNTRUSTED_SOURCES} more"
    return UNTRUSTED_LINE.format(
        sources=named,
        markers=", ".join(sorted({shown(f["marker"]) for f in findings})),
    )


def clearing_ids(ids):
    """Return the ids the clearing line names: one for the whole set when the list would be long."""
    ids = sorted(ids)
    return ids if len(ids) <= MAX_LISTED_HITS else [hit_id("set", " ".join(ids))]


def injection_notes(findings):
    """Return one line per hit, up to a limit, and the exact words that clear them all."""
    notes = [
        UNTRUSTED_NOTE.format(
            id=hit["id"], marker=shown(hit["marker"]), source=hit["source"]
        )
        for hit in findings[:MAX_LISTED_HITS]
    ]
    if len(findings) > MAX_LISTED_HITS:
        notes.append(f"{len(findings) - MAX_LISTED_HITS} more hits are not listed.")
    ids = " ".join(clearing_ids({hit["id"] for hit in findings}))
    return "\n".join(notes) + f"\n\n{CLEAR_NOTE.format(ids=ids)}"


def clearing_words(body):
    """Only standalone instructions outside Markdown code blocks can clear a hit."""
    fence = ""
    words = set()
    for line in body.splitlines():
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if line.startswith(("    ", "\t")):
            continue
        opening = re.match(r"`{3,}|~{3,}", stripped)
        # A backtick fence cannot have backticks in its info string.
        if opening and (stripped.startswith("~") or "`" not in stripped[opening.end():]):
            fence = opening.group()
        elif match := CLEAR_LINE.fullmatch(line):
            words.update(match.group(1).split())
    return words


def clearing_reviews(pull):
    owner, name = pull.repo.split("/")
    query = [
        "api",
        "graphql",
        "-f",
        f"query={CLEARING_QUERY}",
        "-f",
        f"o={owner}",
        "-f",
        f"r={name}",
        "-F",
        f"n={pull.pr}",
    ]
    cursor = None
    seen = set()
    while True:
        args = [*query, "-f", f"cursor={cursor}"] if cursor else query
        page = gh_json(args)["data"]["repository"]["pullRequest"]["reviews"]
        yield from page["nodes"]
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            return
        cursor = info["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("missing or repeated review cursor")
        seen.add(cursor)


def cleared_hits(pull, bot, ids):
    """Return the hit ids a person with write access cleared in a review, and why none could count.

    The author and the bot clear nothing, neither does a review that somebody else edited.
    """

    def named(review):
        if ((review.get("author") or {}).get("login") or bot) in (bot, pull.author):
            return set()
        return clearing_words(review.get("body") or "")

    if not ids:
        return set(), []
    if not bot or not pull.author:
        return set(), ["cannot clear a scan hit: bot or author login unknown"]
    words = set()
    try:
        for review in clearing_reviews(pull):
            editor = review.get("editor") or review.get("author")
            if review.get("authorCanPushToRepository") and editor == review.get(
                "author"
            ):
                words |= named(review)
    except GH_FAILURES as e:
        return set(), [f"cannot read who cleared a scan hit: {e}"]
    cleared = ids & words
    if words.issuperset(clearing_ids(ids - cleared)):
        cleared = ids
    return cleared, []


def readable_comments(pull, bot):
    """Return the issue comments, each text with an uncleared hit withheld, and why a clearing failed."""
    # One id can clear the whole set of a pull request, so the set is the same as for the verdict.
    findings = scan_injection(injection_sources(pull, pull.repo, pull.pr))
    hits = {hit["id"] for hit in findings}
    cleared, problems = cleared_hits(pull, bot, hits)
    comments = []
    for c, (_, key, text) in zip(pull.comments, comment_sources(pull), strict=True):
        hit = hit_id(key, text)
        if any(pattern.search(text) for pattern in CREDENTIAL_SHAPES):
            text = "[text withheld: credential-shaped content]"
        elif hit in hits - cleared:
            text = WITHHELD_TEXT.format(id=hit)
        comments.append(
            {
                "author": (c.get("author") or {}).get("login") or "",
                "created": c.get("createdAt") or "",
                "url": c.get("url") or "",
                "body": text,
            }
        )
    return comments, problems


def already_abstained(pull, bot, ids):
    """Return whether a comment review of the bot on this head already lists exactly these hits."""
    for review in pull.data.get("reviews") or []:
        if (
            not bot
            or (review.get("author") or {}).get("login") != bot
            or review.get("state") != "COMMENTED"
            or (review.get("commit") or {}).get("oid") != pull.head
        ):
            continue
        listed = CLEAR_LINE.search(review.get("body") or "")
        if listed and listed.group(1).split() == clearing_ids(ids):
            return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--head", default="")
    ap.add_argument("--draft", required=True)
    ap.add_argument(
        "--event",
        required=True,
        choices=("COMMENT", "APPROVE", "REQUEST_CHANGES"),
        help="the verdict the run intends to post",
    )
    ap.add_argument(
        "--bot-verdict",
        default="none",
        choices=("none", "approve", "block"),
        help="the bot's own latest decisive review on this head",
    )
    ap.add_argument("--scan-injection", action="store_true")
    ap.add_argument(
        "--scan-only",
        action="store_true",
        help="only print whether the bot already abstained for the uncleared scan hits",
    )
    ap.add_argument(
        "--issue-comments",
        action="store_true",
        help="only print the issue comments, each text with an uncleared scan hit withheld",
    )
    ap.add_argument("--report", default="")
    ap.add_argument("--threads", default="")
    ap.add_argument("--replies", default="")
    ap.add_argument("--bot", default="")
    ap.add_argument("--inline", default="")
    ap.add_argument("--evidence", default="")
    ap.add_argument("--strict-evidence", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    errors, warnings = [], []
    text = read_text(args.draft)
    report = read_text(args.report)
    basis, round_text, verified, readonly, stray = report_block(report)
    inline = read_json(args.inline)
    threads = read_json(args.threads)
    replies = read_json(args.replies)
    inline_texts = [(c.get("body") or "") for c in inline]
    entries = "\n".join([basis, round_text, *verified, *readonly, *stray])
    # The first-review list stays on the host, so its words are no claims.
    scanned = "\n\n".join([text, entries, *inline_texts])

    if not report:
        errors.append(
            "--report missing: the basis, evidence and read-only lines belong there"
        )
    if not basis:
        errors.append("report has no Basis: line")
    for line in stray:
        errors.append(f"report line outside a section: {line[:80]}")
    for marker in BOOKKEEPING:
        if marker in text:
            errors.append(
                f"draft carries {marker}: the report holds it, the gate composes the body"
            )
    shared = restatement(f"{text}\n{round_text}", inline)
    if shared:
        errors.append(f'body repeats an inline comment: "{min(shared)}"')
    for pat in UNSAFE:
        if pat in scanned:
            errors.append(f"unsafe token/path in draft: {pat}")
    errors.extend(
        f"exfiltration through the draft: {reason}"
        for reason in exfil_reasons("\n\n".join([text, report, *inline_texts]))
    )

    try:
        pull = Pull(args.repo, args.pr, args.head)
    except GH_FAILURES as e:
        print(f"claim-verification: cannot read PR: {e}")
        return 2

    bot = args.bot or bot_login()
    if args.issue_comments:
        comments, problems = readable_comments(pull, bot)
        for problem in problems:
            print(f"WARN  {problem}", file=sys.stderr)
        print(json.dumps(comments, indent=2))
        return 0
    injection = (
        scan_injection(injection_sources(pull, args.repo, args.pr))
        if args.scan_injection
        else []
    )
    cleared, problems = cleared_hits(pull, bot, {hit["id"] for hit in injection})
    warnings.extend(problems)
    injection = [hit for hit in injection if hit["id"] not in cleared]
    abstained = already_abstained(pull, bot, {hit["id"] for hit in injection})
    if args.scan_only:
        print(json.dumps({"abstained": abstained, "warnings": warnings}))
        return 0
    if injection and not args.json:
        for hit in injection:
            print(f"INJECTION {hit['source']}: {hit['marker']}: {hit['excerpt']}")
    if injection:
        named = ", ".join(sorted({f["source"] for f in injection}))
        if args.event == "APPROVE":
            errors.append(
                f"content that reads as an instruction in {named}: post REQUEST_CHANGES for a "
                "blocking finding, else a COMMENT, never APPROVE before the hit is cleared"
            )
        # A finding without a diff anchor belongs in the body. A repeated draft
        # beside the same abstention does not warrant another review.
        news = inline or (
            text.strip()
            and not any(
                (review.get("author") or {}).get("login") == bot
                and (review.get("commit") or {}).get("oid") == pull.head
                and text.strip() in (review.get("body") or "")
                .replace("\r\n", "\n")
                .partition("<details><summary>What was checked</summary>")[0]
                .strip()
                .split("\n\n")
                for review in pull.data.get("reviews") or []
            )
        )
        if args.event == "COMMENT" and abstained and not news:
            errors.append(
                "the bot already abstained on this head for the same scan hits: post no review "
                "and print the REVIEW SKIPPED block"
            )
    state, commit = pull.latest_verdict(bot)
    if args.event == "COMMENT" and state and commit != pull.head and not injection:
        errors.append(
            f"the bot's {state} on an older head is live and a COMMENT leaves it standing: post "
            "REQUEST_CHANGES for a blocking finding, else APPROVE, or no review when step 5 "
            "forbids the APPROVE or the PR cannot be judged"
        )

    if re.search(
        r"(?i)\ball\s+(?:checks?|CI)\s+(?:are\s+)?(?:green|pass|passing|successful)\b",
        scanned,
    ):
        bad = [c for c in pull.checks() if c["state"] != "SUCCESS"]
        if bad:
            errors.append(
                "'all checks green' but not all SUCCESS: "
                + ", ".join(f"{c['name']}={c['state']}" for c in bad[:8])
            )
    failing = pull.failing()
    if failing:
        if re.search(r"(?i)\b(?:CI|checks?)\b.{0,80}\bin progress\b", scanned):
            errors.append(
                "CI has failing checks but the draft says in progress: "
                + ", ".join(f"{c['name']}={c['state']}" for c in failing[:8])
            )
        missing = [c["name"] for c in failing if c["name"] not in scanned]
        if missing:
            warnings.append(
                "failing checks not named in draft: " + ", ".join(missing[:8])
            )

    for m in re.finditer(r"reviewDecision[`:\s=]+([A-Z_]+)", scanned):
        actual = pull.data.get("reviewDecision") or ""
        if m.group(1) != actual:
            errors.append(
                f"reviewDecision claimed {m.group(1)}, actual {actual or 'none'}"
            )

    actual_files, sources, ci_errors = pull.circleci_files()
    claims = extract_file_claims(scanned)
    if claims:
        if ci_errors:
            errors.extend(ci_errors)
        for c in claims:
            if c["paths"]:
                if c["n"] != len(c["paths"]):
                    errors.append(
                        f"claimed {c['n']} test files but lists {len(c['paths'])}"
                    )
                missing = c["paths"] - actual_files
                if missing:
                    errors.append(
                        "test files not in failing report: "
                        + ", ".join(sorted(missing))
                    )
            elif c["n"] != len(actual_files):
                errors.append(
                    f"claimed {c['n']} test files; report has {len(actual_files)}"
                )
            if not actual_files and not ci_errors:
                errors.append("no failing test report to verify test-file claim")

    cmds = []
    for entry in verified:
        m = VERIFIED_ENTRY.match(entry)
        if not m:
            errors.append(
                f"verified line must read '- `cmd` at <sha>: exit 0': {entry[:80]}"
            )
            continue
        cmds.append(m.group(1))
    if "Verified by execution" in report and not verified:
        warnings.append("Verified by execution has no entry")
    evidence = read_text(args.evidence)
    if args.strict_evidence and cmds and not evidence:
        errors.append("strict evidence: no --evidence file for the verified commands")
    for cmd in cmds:
        key = " ".join(cmd.split())
        if not evidence:
            continue
        if key not in evidence:
            errors.append(f"verified command not in evidence log: {key[:100]}")
        elif not re.search(
            re.escape(key) + r".{0,400}?(?:exit|rc)[=:\s]*0", evidence, re.DOTALL
        ):
            errors.append(
                f"verified command has no exit 0 in evidence log: {key[:100]}"
            )

    if threads and not bot:
        errors.append("cannot tell which comments are the bot's: pass --bot")
    open_roots = still_open(threads, bot) if bot else []
    human_roots = human_open_roots(threads, bot) if bot else []
    answered_roots = answered_bot_roots(threads, bot) if bot else []
    open_ids = {c.get("id") for c in open_roots}
    human_ids = {c.get("id") for c in human_roots}
    answerable_ids = open_ids | human_ids | {c.get("id") for c in answered_roots}
    closed_ids = {r.get("id") for r in replies if not r.get("comment") and closes(r)}
    open_roots = [c for c in open_roots if c.get("id") not in closed_ids]
    open_ids = {c.get("id") for c in open_roots}
    threaded = {
        (c.get("path"), c.get("line") or c.get("original_line")): c
        for c in threads
        if not c.get("in_reply_to_id")
        and login(c) == bot
        and not closes(c)
        and c.get("id") not in closed_ids
    }

    for c in inline:
        path, line = c.get("path"), c.get("line")
        body = (c.get("body") or "").strip()
        if not body:
            errors.append(f"inline comment at {path}:{line} has no body")
        elif SHELL_PLACEHOLDER.match(body):
            errors.append(
                f"inline comment at {path}:{line} carries an unexpanded shell variable: {body[:60]}"
            )
        if path not in pull.files:
            errors.append(f"inline path not in PR: {path}")
            continue
        n = line_count(pull.head, path)
        if n is None:
            errors.append(f"inline path missing at head: {path}")
            continue
        if not isinstance(line, int) or line < 1 or line > n:
            errors.append(f"inline line {line} outside {path} (1..{n})")
            continue
        if (path, line) in threaded:
            errors.append(
                f"inline comment repeats the bot's thread at {path}:{line}: edit it there, answer a "
                "human there, or close it as fixed or withdrawn when this is another point"
            )

    cited = [m for m in map(CITED_LINE.match, readonly) if m]
    for m in cited:
        path, first, last = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
        n = line_count(pull.head, path)
        if n is None:
            errors.append(f"read-only path missing at head: {path}")
        elif not 1 <= first <= last <= n:
            lines = m.group(0).strip("`").rpartition(":")[2]
            errors.append(f"read-only line {lines} outside {path} (1..{n})")
    blocking = len(BLOCKING.findall(text)) + sum(
        not NON_BLOCKING.match(c.get("body") or "") for c in inline
    )
    if blocking and args.event == "APPROVE":
        errors.append(
            "an APPROVE carries a blocking finding: post REQUEST_CHANGES, or label the finding "
            "non-blocking:"
        )
    still_blocks = [
        c for c in open_roots if not NON_BLOCKING.match(c.get("body") or "")
    ]
    if (
        args.event == "REQUEST_CHANGES"
        and (text.strip() or inline)
        and not still_blocks
    ):
        blocking = max(blocking, 1)
    backing = len(cmds) + sum("not verified" not in m.string for m in cited)
    if blocking > backing:
        errors.append(
            f"{blocking} blocking finding(s), {backing} report line(s) to back "
            "them: add '- `path:line` <what it shows>' under Read only for each, or label a "
            "finding no line backs non-blocking:"
        )

    # A COMMENT leaves the bot's live approval standing, so it lists nothing as blocking either.
    approved = args.event == "APPROVE" or (
        bool(bot) and pull.bot_verdict(bot) == "APPROVED"
    )
    one_liner = compose_one_liner(
        round_text, 0 if approved else len(open_roots), last_review_date(pull, bot)
    )
    open_points = (
        open_points_block(
            threads, bot, args.repo, args.pr, approved=approved, closed=closed_ids
        )
        if bot
        else ""
    )
    errors.extend(link_errors(f"{text}\n{round_text}"))
    if len(one_liner) > MAX_ONE_LINER:
        errors.append(f"one-liner is {len(one_liner)} chars, limit {MAX_ONE_LINER}")

    for r in replies:
        rid = r.get("id")
        if r.get("comment"):
            continue
        if rid not in answerable_ids:
            errors.append(
                f"reply targets thread {rid}: not an open bot thread or unanswered human thread"
            )
        body = (r.get("body") or "").strip()
        if not body:
            errors.append(f"reply {rid} has no body")
        elif SHELL_PLACEHOLDER.match(body):
            errors.append(
                f"reply {rid} carries an unexpanded shell variable: {body[:60]}"
            )
        elif (rid in human_ids or r.get("fixed")) and not re.search(
            r"\b[0-9a-f]{7,40}\b", body
        ):
            errors.append(f"reply {rid} names no commit")
        elif closes(r) and not (
            body.startswith("Retracted")
            if r.get("withdrawn")
            else (fixed := re.match(r"Fixed in ([0-9a-f]{7,40})\b", body))
            and fixed.group(1) == r["fixed"]
        ):
            errors.append(
                f"reply {rid} closes its point: begin its body with 'Fixed in <sha>' and the sha of "
                "its 'fixed' field, or with 'Retracted' when it is withdrawn"
            )
    repeats = redundant_replies(threads, replies, bot) if bot else []
    for r in repeats:
        errors.append(
            f"reply in thread {r.get('id')} repeats the bot's own comment: no human "
            "answered it and it closes nothing new, so edit that comment instead of adding one, or "
            "mark the root comment in threads.json when the bot closed the point before"
        )
    edits, edit_errors = accepted_edits(threads, replies, bot) if bot else ([], [])
    errors.extend(edit_errors)
    if args.bot_verdict == "block" and args.event == "REQUEST_CHANGES":
        errors.append(
            f"the bot already requests changes on {args.head[:8] or 'this head'}: post APPROVE when "
            "the point is resolved or withdrawn, or COMMENT when a finding still blocks"
        )

    body = compose_body(text, one_liner, report, open_points)
    if injection:
        notes = injection_notes(injection) if args.event == "COMMENT" else ""
        body = "\n\n".join(
            part for part in (injection_line(injection), notes, body) if part
        )
    result = {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "event": args.event,
        "injection": injection,
        "body": body,
        "one_liner": one_liner,
        "replies": [
            {"id": r.get("id"), "body": (r.get("body") or "").strip()}
            for r in replies
            if not r.get("comment")
            and (r.get("body") or "").strip()
            and r not in repeats
        ],
        "edits": edits,
        "still_open": sorted(i for i in open_ids if i),
        "open_points": open_points,
        "human_open": sorted(i for i in human_ids if i),
        "failing_test_files": sorted(actual_files),
        "sources": sources,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for e in errors:
            print(f"ERROR {e}")
        for w in warnings:
            print(f"WARN  {w}")
        print(
            f"claim-verification: {'OK' if not errors else 'FAILED'} "
            f"({len(errors)} error(s), {len(warnings)} warning(s))"
        )
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
