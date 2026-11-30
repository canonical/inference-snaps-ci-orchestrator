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

The orchestrator handles transient GitHub outages when applying the test label by
retrying with exponential backoff.
