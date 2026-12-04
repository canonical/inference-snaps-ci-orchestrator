# Inference Snaps CI Orchestrator

The CI orchestrator runs lab tests for eligible Renovate dependency updates in
onboarded inference snaps and merges them once the tests and other checks pass.

## How it works

The [Run CI Orchestrator](.github/workflows/run-orchestrator.yaml) workflow calls
[`orchestrator.py`](orchestrator.py) to:

1. Find open, non-draft Renovate PRs that update dependencies requiring lab tests.
2. Trigger the lab workflow with the `trigger-tests` label and track the run and its
   result in a PR comment.
3. Merge only the tested commit, and only after the lab tests and other checks pass.

When GitHub rate-limits a read, the orchestrator honors `Retry-After` or the
quota reset time. If there is no such hint, the required wait exceeds one
minute, the read runs out of attempts, or a write is rate-limited, it defers the
rest of the scan to the next scheduled run. A rate limit reported in a GraphQL
response also defers the scan, even when the HTTP status is 200.

## Development

From the repository root, create and activate a virtual environment, then install
the dependencies:

```shell
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

Sign in to the GitHub CLI with `gh auth login` if you haven't already. Run the
orchestrator against a single repository in dry-run mode (the default unless
`DRY_RUN=false` is set), or pass `--apply` to allow comments, labels, and merges:

```shell
GITHUB_TOKEN="$(gh auth token)" python3 orchestrator.py --repo canonical/deepseek-r1-snap
# Explicitly enable writes:
GITHUB_TOKEN="$(gh auth token)" python3 orchestrator.py --apply --repo canonical/deepseek-r1-snap
```
