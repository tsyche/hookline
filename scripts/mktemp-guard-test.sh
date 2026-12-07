#!/usr/bin/env bash
# Every test script that calls mktemp must abort when it fails. Carrying on
# leaves the sandbox HOME empty, so fixtures get written under / instead.
set -u

cd "$(dirname "$0")/.." || exit 1
fake=$(mktemp -d "${TMPDIR:-/tmp}/hookline-guard.XXXXXX") || exit 1
trap 'rm -rf "$fake"' EXIT

printf '#!/bin/sh\nexit 1\n' > "$fake/mktemp"
chmod +x "$fake/mktemp"

fails=0
for s in scripts/*-test.sh scripts/hook-golden.sh; do
  [ "$s" = scripts/mktemp-guard-test.sh ] && continue
  grep -q 'mktemp' "$s" || continue
  out=$(PATH="$fake:$PATH" timeout 60 bash "$s" 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ] && [[ "$out" == *"mktemp failed"* ]]; then
    echo "PASS $s"
  else
    echo "FAIL $s (rc=$rc)"
    fails=$(( fails + 1 ))
  fi
done

[ "$fails" -eq 0 ]
