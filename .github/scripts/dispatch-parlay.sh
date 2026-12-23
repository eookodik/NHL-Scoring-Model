#!/usr/bin/env bash
set -euo pipefail

if [[ -z "${GH_TOKEN:-}" ]]; then
  echo "::warning::No cross-repository token is configured; parlay refresh was not triggered."
  exit 0
fi

if ! status=$(curl --silent --show-error --retry 3 --retry-max-time 30 \
  --connect-timeout 10 --max-time 60 --output /dev/null --write-out '%{http_code}' \
  -X POST \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/repos/eookodik/Cross-Sport-Parlay-Builder/dispatches \
  -d '{"event_type":"model-updated"}'); then
  echo "::error::Could not contact GitHub to trigger the parlay refresh."
  exit 1
fi

case "$status" in
  204)
    echo "Triggered the cross-sport parlay refresh."
    ;;
  401|403|404)
    echo "::warning::Parlay refresh was not triggered (HTTP $status); configure GH_PAT with access to Cross-Sport-Parlay-Builder."
    ;;
  *)
    echo "::error::Parlay refresh failed with HTTP $status."
    exit 1
    ;;
esac
