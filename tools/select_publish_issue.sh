#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
shopt -s nullglob
files=(data/issues/[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].json)
if (( ${#files[@]} == 0 )); then
  echo "::error::No dated issue JSON found." >&2
  exit 1
fi
latest="${files[${#files[@]}-1]}"
date="${REQUESTED_DATE:-}"
if [[ "${REBUILD_ALL:-false}" == true ]]; then
  if [[ -n "$date" ]]; then
    echo "::error::Choose a date or rebuild_all, not both." >&2
    exit 1
  fi
  printf 'mode=all\n' >> "$GITHUB_OUTPUT"
elif [[ -z "$date" ]]; then
  printf 'mode=single\npath=%s\nis_latest=true\n' "$latest" >> "$GITHUB_OUTPUT"
elif [[ "$date" =~ ^[0-9]{8}$ && -f "data/issues/$date.json" ]]; then
  path="data/issues/$date.json"
  is_latest=false
  if [[ "$path" == "$latest" ]]; then is_latest=true; fi
  printf 'mode=single\npath=%s\nis_latest=%s\n' "$path" "$is_latest" >> "$GITHUB_OUTPUT"
else
  echo "::error::Date must be YYYYMMDD and match a committed issue." >&2
  exit 1
fi
