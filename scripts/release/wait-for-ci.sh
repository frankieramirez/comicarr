#!/usr/bin/env bash
# Wait for this commit's push-to-main CI runs, and fail unless all of them pass.
#
#   wait-for-ci.sh OWNER/REPO SHA WORKFLOW_FILE...
#
# The Version Packages PR is pushed with GITHUB_TOKEN, which starts no
# pull_request workflows, so the runs on main are the first time the release
# commit is tested. Needs `gh` with actions:read.
set -euo pipefail

repo=$1
sha=$2
shift 2

interval=${WAIT_INTERVAL_SECONDS:-30}
deadline=$((SECONDS + ${WAIT_TIMEOUT_SECONDS:-5400}))

for workflow in "$@"; do
  while true; do
    # "status conclusion url" of the newest push run for this commit, or empty.
    run=$(gh api "repos/${repo}/actions/workflows/${workflow}/runs?head_sha=${sha}&event=push&per_page=1" \
      --jq '.workflow_runs[0] // empty | "\(.status) \(.conclusion) \(.html_url)"') || run=""
    read -r status conclusion url <<<"${run:-missing none none}"

    if [ "$status" = "completed" ]; then
      if [ "$conclusion" = "success" ]; then
        echo "${workflow}: passed"
        break
      fi
      echo "::error::${workflow} finished as ${conclusion} for ${sha}: ${url}. Nothing was published. Re-run it, then re-run this job."
      exit 1
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::Timed out waiting for ${workflow} (${status}) for ${sha}. Nothing was published."
      exit 1
    fi
    echo "${workflow}: ${status}, waiting"
    sleep "$interval"
  done
done
