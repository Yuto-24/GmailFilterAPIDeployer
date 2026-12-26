#!/usr/bin/env bash
# Run from the repository root. The caller supplies explicit time windows.
set -eu
: "${MASTER:?Set MASTER to the absolute path of the deployed XML}"
plan="$PWD/local/run_plan.json"

# A single-file bind mount can still point at the original inode after a
# deployer save_json (os.replace). Recheck the host paths before publishing.
before=$(sha256sum -- "$MASTER" "$plan")
result=$(docker run --rm --pull never --read-only --tmpfs /tmp:rw,mode=1777 \
  --env-file .env --entrypoint python \
  --mount "type=bind,src=$MASTER,dst=/input/master.xml,readonly" \
  --mount "type=bind,src=$plan,dst=/input/plan.json,readonly" \
  --mount "type=bind,src=$PWD/local/message_token.json,dst=/input/token.json,readonly" \
  gmail-audit:local -m scripts.live_weekly_audit "$@" \
  --master /input/master.xml --plan /input/plan.json --token /input/token.json)
after=$(sha256sum -- "$MASTER" "$plan")
if [[ "$before" != "$after" ]]; then
  echo '監査中にホスト側の Master または配備記録が変わりました。' >&2
  exit 1
fi
printf '%s\n' "$result"
