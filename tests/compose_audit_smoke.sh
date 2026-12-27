#!/usr/bin/env bash
# Local image only. No host Python, real settings, OAuth, Slack or external network.
set -eu
: "${AUDIT_TEST_IMAGE:?Specify a locally built audit image}"
docker image inspect "$AUDIT_TEST_IMAGE" >/dev/null
export AUDIT_TEST_IMAGE
trial=$(mktemp -d)
trap 'rm -rf -- "$trial"' EXIT
export AUDIT_INPUT_DIR="$trial/input" AUDIT_SETTINGS_DIR="$trial/settings" AUDIT_STATE_DIR="$trial/state"
export LOCAL_UID="$(id -u)" LOCAL_GID="$(id -g)" AUDIT_ENABLED=false
mkdir "$AUDIT_INPUT_DIR" "$AUDIT_SETTINGS_DIR" "$AUDIT_STATE_DIR"
cat > "$trial/compose.test.yaml" <<'YAML'
services:
  audit-worker:
    image: ${AUDIT_TEST_IMAGE}
    network_mode: none
    environment:
      PYTHONPATH: /app:/app/tests
    volumes:
      - ./tests:/app/tests:ro
    tmpfs:
      - /tmp:rw,mode=1777
YAML
run_worker() {
  docker compose --env-file /dev/null -p "audit-test-$$" -f compose.yaml -f "$trial/compose.test.yaml" \
    run --no-deps --pull never -T --rm "$@"
}
run_worker audit-worker --help >/dev/null
# Prepare only the temporary input/settings mounts. Both are read-only on the worker.
docker run --rm --network none --read-only --user "$LOCAL_UID:$LOCAL_GID" \
  -i --mount "type=bind,src=$trial,dst=/trial" -v "$PWD/tests:/app/tests:ro" \
  -e PYTHONPATH=/app:/app/tests --entrypoint python "$AUDIT_TEST_IMAGE" - <<'PY'
from pathlib import Path
from test_audit_worker import CONFIG, live, write_xml
master = Path("/trial/input/mailFilters_v1.0.0_master.xml")
write_xml(master, [{"from": "ads@example.invalid", "label": "Action/Delete"}])
live.d.save_json(master.parent / "run_plan.json",
                 {"account": CONFIG["expected_email"], "target_sha256": live.d.file_hash(master)})
live.d.save_json(Path("/trial/settings/schedule.json"), CONFIG)
Path("/trial/settings/slack_bot_token").write_text("xoxb-synthetic")
PY
for expected in 1 0; do
  run_worker --entrypoint python audit-worker - "$expected" <<'PY'
import sys
from test_audit_worker import FakeGmail, NOW, mock_slack, patch, live, worker
with mock_slack() as posts, patch.object(live, "reader", return_value=FakeGmail()) as auth, patch("time.sleep"):
    assert worker.cycle(lambda: NOW) == "sent"
    assert len(posts) == auth.call_count == int(sys.argv[1])
    if posts:
        assert posts[0]["channel"] == "C0CME3RHG2D"
        assert "追加候補 2件" in posts[0]["text"]
    print("mock notifications", len(posts))
PY
  if [ "$expected" = 1 ]; then
    cp -R "$AUDIT_STATE_DIR" "$trial/migrated"
    export AUDIT_STATE_DIR="$trial/migrated"
  fi
done
