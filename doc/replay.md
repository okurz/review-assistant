# Replay against a human reference

`review-quality` compares two ways to run the same review. `review-replay` asks whether a review is
good: it gives frozen pull requests to a reviewer command and scores the findings against points
that people raised. It posts nothing and makes no network call itself.

```sh
review-replay set.json \
  --reviewer '/path/to/reviewer {model}' --reviewer-model provider/model-a \
  --judge 'pi --no-mcp --no-tools --model {model} -p' --judge-model provider/model-b
```

The two models must differ; the part of the name after the last `/` is compared, so leave out a
suffix such as `:high`, which would hide that they are the same. The report goes to
`~/.cache/review-bot/replay/<time>/` or `--report`: `report.md` has the numbers, `results.json` also
every finding and match. The exit code is 1 when a pull request had to be dropped, 2 on a usage error.

A run costs one reviewer call per pull request and repetition, plus one judge call for each review
with findings, one after the other. A failed call or an unusable answer is tried three times in all,
30 seconds apart.

## Set file

`tests/review-replay-example/set.json` is a small invented example. Paths are relative to the set.

| field | content |
|---|---|
| `ai_assisted_reviewers` | logins whose reviews are AI-assisted; their points get a recall of their own |
| `cases[].repository`, `number` | the pull request, listed once; the reviewer does not get the number |
| `cases[].base`, `head` | the commits; `head` is the one the people reviewed, not the merged one |
| `cases[].diff`, `commits` | files with the diff and the commit messages from `base` to `head` |
| `cases[].approved_without_point` | true when a person approved and nobody raised a point |
| `cases[].points[]` | `id`, `text`, `catchability`, `confirmed`, `reviewer` |
| `cases[].traps[]` | `id` and `text` of a claim known to be wrong |

`catchability` is `diff_only`, `repo_context`, `domain_knowledge`, `needs_execution` or
`preference`. Only points that are `confirmed` and `diff_only` or `repo_context` are scored.

Leave the pull request description out: today's text may describe the fix. The report counts the
scored points per reviewer; if one person supplies most of them, the recall measures that person's
habits.

## Commands

Both commands read one JSON object on stdin and run in an empty directory, so name files and
programs by absolute path or from `PATH`. The last JSON object on stdout is the answer. The `task`
field of the input says what to do and which form the answer has.

- The reviewer gets `repository`, `base`, `head`, `diff` and `commits`. It answers with `findings`,
  each with a `severity` (`blocking`, `non-blocking` or `nitpick`) and a `text`.
- The judge gets the same, the findings with a `number`, and `id` and `text` of the scored points
  and of the traps. It answers with the numbers that match each point and trap, and with the
  blocking findings the diff contradicts. It sees no code outside the diff, so it cannot refute a
  finding that rests on such code.

The replay cannot stop a command from looking up the pull request or reading the set. Run a reviewer
that has tools without `gh`, with no network besides the model, and with a checkout that ends at
`head`. `/review-as-bot` needs GitHub and cannot be the reviewer as it is. The judge reads text of
strangers too and gets everything on stdin: run it without tools.

## Numbers

| metric | meaning |
|---|---|
| Recall, human reviewers | scored points with at least one matching finding; AI-assisted ones apart |
| Trap hits | wrong claims repeated, in the whole set; the target is 0, `n/a` is a set without traps |
| False blocks per PR | blocking findings that the judge calls unsupported and that match no scored point, that repeat a trap, or that stand on a pull request with `approved_without_point` |
| Findings and nitpicks per PR | how much text the author gets; nitpicks count as findings too |

Read the numbers together: a higher recall that comes with more findings is no improvement. `spread`
is the highest minus the lowest repetition. Run one configuration first; a difference between two
configurations that is not larger than this spread says nothing. A pull request without a usable
answer in one repetition is left out of all of them, so compare only reports that dropped the same.

Compare configurations with each other and not with reviews the bot posted: a set chosen for what the
bot missed makes any new run look better.
