# review-assistant

The review bot that posts as [`os-autoinst-review`](https://github.com/os-autoinst-review) on
openQA and related repositories: the `/review-as-bot` and `/review-as-bot-batch` commands, the
checklist and risk rules the review reads, the claim gate that composes the posted body, the driver
that runs the loop, and the sandbox a session runs in.

Status: these files are what posts today, installed on the operator's host as links. The Hermes
container this repository is named for will carry the same protocol later, so today's files are the
reference implementation, not a copy of another checkout.

| path | content |
|---|---|
| `review-bot-batch` | the driver: one isolated session per PR, cycle bounds, sharding |
| `review-bot-cleanup` | cleans up the bot's own duplicate reviews, blocks and comments |
| `review-feedback` | collects reviewer feedback and opens evidence-gated policy proposal PRs |
| `review-loop-supervise` | keeps N shard batches fed and replaces a stalled one |
| `review-loop-record`, `review-loop-shim/` | cycle findings record, `gh-as-bot` shim for loop runs |
| `pi-review-bwrap`, `review-sandbox-argv` | the sandbox: allowlist, bind list, systemd scope |
| `review-quality` | host-versus-sandbox quality comparison |
| `commands/review-as-bot.md` | the command: triage, findings, verdict, replies, submission |
| `commands/review-as-bot-batch.md` | the batch entry point: one isolated session per PR |
| `tools/verify-review-claims.py` | the claim gate: composes the body, checks evidence, threads and the verdict |
| `review-checklist.md` | the checklist the command reads as the basis of every review |
| `review-elevated-risk.md` | the mandatory items when the head's CI is not green |
| `tests/` | tests for the driver, the sandbox, the quality run and the gate |

## Install

The loop reads the agent files from the personal opencode config and starts the tools from `~/bin`,
so a checkout of this repository is installed as links in both:

```sh
cd ~/.config/opencode
ln -sf ../../../local/os-autoinst/review-assistant/commands/review-as-bot.md commands/review-as-bot.md
ln -sf ../../../local/os-autoinst/review-assistant/commands/review-as-bot-batch.md commands/review-as-bot-batch.md
ln -sf ../../../local/os-autoinst/review-assistant/tools/verify-review-claims.py tools/verify-review-claims.py
ln -sf ../../../local/os-autoinst/review-assistant/tests/test_verify_review_claims.py tests/test_verify_review_claims.py
ln -sf ../../local/os-autoinst/review-assistant/review-checklist.md review-checklist.md
ln -sf ../../local/os-autoinst/review-assistant/review-elevated-risk.md review-elevated-risk.md

cd ~/bin
ln -sf ../local/os-autoinst/review-assistant/review-bot-batch review-bot-batch
ln -sf ../local/os-autoinst/review-assistant/review-bot-cleanup review-bot-cleanup
ln -sf ../local/os-autoinst/review-assistant/review-feedback review-feedback
ln -sf ../local/os-autoinst/review-assistant/review-quality review-quality
ln -sf ../local/os-autoinst/review-assistant/review-sandbox-argv review-sandbox-argv
ln -sf ../local/os-autoinst/review-assistant/pi-review-bwrap pi-review-bwrap
ln -sf ../local/os-autoinst/review-assistant/review-loop-supervise review-loop-supervise
ln -sf ../local/os-autoinst/review-assistant/review-loop-record review-loop-record
ln -sf ../local/os-autoinst/review-assistant/review-loop-shim review-loop-shim
```

The command names its gate and checklist by the installed paths, so a move while it posts means
updating those paths. The sandbox binds this checkout besides the config (see
`review-sandbox-argv`): bubblewrap does not follow a link out of a bound tree, so a bind of the
config alone reads broken links.

`gh-as-bot` and `glab-as-bot` stay in [`okurz/scripts`](https://github.com/okurz/scripts): they
carry the credentials. Tokens, model routes and `~/.cache/review-bot` stay on the host.

## Feedback loop

`review-feedback collect` reads bot review threads and reactions through `gh-as-bot` into
`~/.local/state/review-assistant/feedback.sqlite`. `review-feedback label` assigns a finding class to
selected events; `review-feedback propose --spec <file>` validates the recurring-evidence threshold
and prints the policy change by default. `--post` with `REVIEW_BOT_POST=1` opens the proposal pull
request on `os-autoinst/review-assistant`; `review-feedback sync` records merged proposals as
accepted and closed ones as rejected so the same key is not reopened.

A proposal spec names one exact line replacement in a policy file:

```json
{
  "key": "regex-anchor",
  "title": "Require full-string regex anchors",
  "file": "review-checklist.md",
  "class": "validation",
  "old": "- Are regexes anchored (`/https?|ftp/` also matches `httpx`, `xftp`)?",
  "new": "- Are regexes anchored with `\\Z` or `fullmatch` (`/https?|ftp/` also matches `httpx`, `xftp`)?",
  "rationale": "Reviewers found a trailing newline bypasses ^...$ in spec validation.",
  "expected_effect": "Malformed keys and classes fail before any GitHub API call."
}
```

`evidence` may list event ids instead of using every event of the class; `security` and `draft` are
booleans, and `repo`/`base` are fixed to `os-autoinst/review-assistant` and `main`.

## Test

```sh
pip install -r requirements-dev.txt
python3 -m pytest tests
```

The `test_review_sandbox.py` cases need `bwrap` and a `gh-as-bot` on `PATH` and skip without them;
the `test_review_sandbox_e2e.py` cases need `REVIEW_BOT_E2E=1` and published pull requests.

The operating experience — setup, tokens, cycle state, symptoms — is documented in
[`os-autoinst/review-operations`](https://github.com/os-autoinst/review-operations).
