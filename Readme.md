# review-assistant

The review bot that posts as [`os-autoinst-review`](https://github.com/os-autoinst-review) on
openQA and related repositories: the `/review-as-bot` and `/review-as-bot-batch` commands, the
checklist and risk rules the review reads, the claim gate that composes the posted body, and the
gate's tests.

Status: the checked-out command and gate are what posts today, driven by
`review-bot-batch` from [`okurz/scripts`](https://github.com/okurz/scripts). The Hermes container
this repository is named for will carry the same protocol later, so today's files are the reference
implementation, not a copy of another checkout.

| path | content |
|---|---|
| `commands/review-as-bot.md` | the command: triage, findings, verdict, replies, submission |
| `commands/review-as-bot-batch.md` | the batch entry point: one isolated session per PR |
| `tools/verify-review-claims.py` | the claim gate: composes the body, checks evidence, threads and the verdict |
| `tests/` | gate tests |
| `review-checklist.md` | the checklist the command reads as the basis of every review |
| `review-elevated-risk.md` | the mandatory items when the head's CI is not green |

## Install

The loop reads the files from the personal opencode config, so a checkout of this repository is
installed as links there:

```sh
cd ~/.config/opencode
ln -sf ../../../local/os-autoinst/review-assistant/commands/review-as-bot.md commands/review-as-bot.md
ln -sf ../../../local/os-autoinst/review-assistant/commands/review-as-bot-batch.md commands/review-as-bot-batch.md
ln -sf ../../../local/os-autoinst/review-assistant/tools/verify-review-claims.py tools/verify-review-claims.py
ln -sf ../../../local/os-autoinst/review-assistant/tests/test_verify_review_claims.py tests/test_verify_review_claims.py
ln -sf ../../local/os-autoinst/review-assistant/review-checklist.md review-checklist.md
ln -sf ../../local/os-autoinst/review-assistant/review-elevated-risk.md review-elevated-risk.md
```

The command names its gate and checklist by the installed paths, so a move while it posts means
updating those paths. The sandbox binds this checkout besides the config (see
`review-sandbox-argv` in `okurz/scripts`): bubblewrap does not follow a link out of a bound tree,
so a bind of the config alone reads broken links.

## Test

```sh
python3 -m pytest tests
```

The operating experience — setup, tokens, cycle state, symptoms — is documented in
[`os-autoinst/review-operations`](https://github.com/os-autoinst/review-operations).
