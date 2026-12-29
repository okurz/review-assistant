# Deployment and runtime

The review bot runs as a single-replica Kubernetes Deployment in a project-managed
namespace. The container carries the current `review-bot-batch` loop, the
`/review-as-bot` command and claim gate, the pinned public openQA and domain
skills, and `pi`. It never mounts the operator's home directory, checkouts or
wrappers.

## Image

The image is built from `Containerfile` and publishes short-SHA tags:

```sh
tag="sha-$(git rev-parse --short=7 HEAD)"
image="ghcr.io/okurz/review-bot:${tag}"
podman build --file Containerfile --tag "$image" .
podman push "$image"
```

The workflow `.github/workflows/container.yml` builds and pushes the same tag on
`main` using the `GHCR_PUSH_TOKEN` repository secret. Pin the deployed tag; do
not deploy `latest`. The image contains no credentials, personal configuration or
private skills.

## Runtime layout

- `HOME=/home/reviewbot`, uid/gid `10001`, read-only root filesystem,
  `RuntimeDefault` seccomp, default AppArmor, dropped capabilities and no
  ServiceAccount token.
- `review-loop-supervise 0` is the container entrypoint. `REVIEW_LOOP_RUNNER=pi`
  runs the nested review session in the same container as the driver. The bot
  `gh` config is mounted at `/home/reviewbot/.config/gh/hosts.yml` and is used by
  both the driver and the session (`REVIEW_BOT_GH=gh`); a split-container
  credential boundary is tracked as a follow-up improvement.
- `/home/reviewbot/.cache/review-bot` is a cluster PVC holding `skipped.json`,
  `deferred.json`, `waits.csv`, the shared `census.json` snapshot and lock, shallow
  clones and `cycle.log`. One shard refreshes the census per 300-second TTL under the
  lock; the other shards reuse the snapshot, with a bounded stale fallback when the
  refresh fails. The manifest requests 10GiB because shallow clones and retained logs
  can approach 2GB; if the cluster cannot expand the PVC online, create a larger PVC,
  copy the directory into it, and update the Deployment's `state` volume claim.
- GitHub reads retry transient 5xx failures with short backoff and rate-limit failures
  with `Retry-After`, the GraphQL reset time, or exponential backoff with jitter. Review
  posts and replies are never retried in the same cycle.
- `/tmp` is a 2 Gi emptyDir for PR worktrees and `/tmp/heartbeat`; `/var/tmp/review-bot`
  is a 512 Mi emptyDir for per-PR logs; `/home/reviewbot/.pi/agent` is a 256 Mi emptyDir
  populated at startup from `/opt/review-bot/pi-agent` because `pi` writes trust and
  session files into its agent directory.
- The liveness and readiness probes require `/tmp/heartbeat` to be younger than
  300 seconds; the supervisor touches it on every loop iteration.

## Secrets

Create `review-bot-secrets` imperatively; never commit real values. It carries a
native `gh` config authenticated as `os-autoinst-review` and the model key:

| key | content | mounted as |
|---|---|---|
| `gh-hosts.yml` | `gh` `hosts.yml` with the bot token | `/home/reviewbot/.config/gh/hosts.yml` |
| `helmcode_api_key` | Helmcode API key | `/home/reviewbot/.secrets/helmcode_api_key` |

Local operators keep using `gh-as-bot` and the local wrappers; the deployment
uses plain `gh` directly (`REVIEW_BOT_GH=gh`). Refresh the Secret when the bot
token or the model key rotates.

A person clears a content scan hit with the line the bot prints, in a pull request review and not in
a comment: GitHub tells an account without push access who may write only for the author of a review
(`authorCanPushToRepository`). When the claim gate cannot read that, the hit stays and the driver
prints a `warning` line.

Copy `contrib/kubernetes/secret-template.yaml` to an untracked file, replace the
placeholders, create the Secret with `kubectl create secret`, and delete the
filled copy. Or create the Secret in the Rancher UI with the same two keys.

## Deploy

1. Ensure the target namespace exists in the project and has enough quota for
   the pod's requests (500m CPU / 1Gi memory) and limits (2 CPU / 4Gi memory).
2. Set the namespace, `storageClassName`, and pinned image tag in an untracked
   overlay or working tree copy; the public manifests use placeholders:
   `namespace: REPLACE_ME`, `storageClassName: REPLACE_ME`,
   `newTag: sha-REPLACE_ME`.
3. Apply `contrib/kubernetes` with the target namespace.
4. Start with a dry run (`REVIEW_LOOP_DRY_RUN=1`, `REVIEW_LOOP_SHARDS=1`): a
   one-off Job or a Deployment pod must produce `--- DRAFT REVIEW` or cycle
   output in its logs with no GitHub writes. The notebook loop can stay live
   during this non-posting verification.
5. Before live posting, stop the notebook loop, seed only the three ledgers onto
   the PVC, verify one live canary, then run the Deployment with
   `REVIEW_LOOP_SHARDS=3` and `REVIEW_LOOP_DRY_RUN=0`.

## Pause, rollback and logs

```sh
kubectl -n <namespace> logs deployment/review-assistant --tail=200 --follow
kubectl -n <namespace> scale deployment review-assistant --replicas=0
```

Rollback is scaling the Deployment to zero, restoring the previous ConfigMap or
Secret if changed, and restarting the notebook supervisor only after confirming
no cluster pod remains. Suspended CronJobs in a shared namespace stay
untouched. The daemon expects the model route `https://api.helmcode.com/v1` and
GitHub over public HTTPS; the NetworkPolicy permits only DNS and public 443
egress, with no ingress.

Internal deployment details (cluster, namespace, quota and Secret names) belong
in the private documentation, not in this public file.
