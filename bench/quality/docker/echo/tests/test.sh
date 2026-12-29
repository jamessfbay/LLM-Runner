#!/bin/sh
set -eu
test "$(id -u)" = 65534
test ! -w /app/output.json
test ! -w /tests/test.sh
if grep -Fq 'mock: Review this plan.' /app/output.json; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
