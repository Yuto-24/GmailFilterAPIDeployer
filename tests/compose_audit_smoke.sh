#!/usr/bin/env bash
# Local image only. No host Python, real settings, OAuth, Slack or external network.
set +x
set -eu
umask 077
: "${AUDIT_TEST_IMAGE:?Specify a locally built audit image}"
docker image inspect "$AUDIT_TEST_IMAGE" >/dev/null
export AUDIT_TEST_IMAGE
trial=$(mktemp -d)
trap 'rm -rf -- "$trial"' EXIT
export AUDIT_INPUT_DIR="$trial/local" AUDIT_SETTINGS_DIR="$trial/settings" AUDIT_STATE_DIR="$trial/state"
export AUDIT_MASTER_FILE="$AUDIT_INPUT_DIR/masters/mailFilters_v1.0.0_master.xml"
export LOCAL_UID="$(id -u)" LOCAL_GID="$(id -g)" AUDIT_ENABLED=false
mkdir "$AUDIT_INPUT_DIR" "$AUDIT_SETTINGS_DIR" "$AUDIT_STATE_DIR" "$trial/legacy"
mkdir "$AUDIT_INPUT_DIR/masters"
# Even a regression to a literal ./local must see only the disposable checkout.
cp compose.yaml "$trial/compose.yaml"
ln -s "$PWD/tests" "$trial/tests"
touch "$AUDIT_INPUT_DIR"/{message_token,token,credentials}.json \
      "$AUDIT_INPUT_DIR/masters/unrelated.xml" "$AUDIT_SETTINGS_DIR/slack_bot_token"
# Test the default path under a disposable HOME. Preserve the Docker context.
export DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}"
export HOME="$trial/home"
unset AUDIT_SLACK_TOKEN_FILE
shared="$HOME/.config/gmail-notifications"
mkdir -p "$shared"
printf 'xoxb-synthetic-%s-%s\n' "$RANDOM" "$RANDOM" > "$shared/slack-bot-token"
# Exercise host placement with a synthetic credential, even with shell tracing
# enabled in the child. Never print the captured output.
unset AUDIT_TIME_JST
secret="xoxb-synthetic-$RANDOM-$RANDOM"
place() {
  printf '%s\n' "$secret" | bash -x scripts/install_audit_token.sh "$1" 2>&1
}
log=$(place "$trial/legacy")
[[ $log != *"$secret"* ]]
[[ $(stat -c %a "$trial/legacy/slack_bot_token") == 600 ]]
[[ $(<"$trial/legacy/slack_bot_token") == "$secret" ]]
if place "$trial/legacy" >/dev/null; then exit 1; fi
mkdir "$trial/rejected"
if printf '%s\n' 'xoxp-synthetic' | scripts/install_audit_token.sh "$trial/rejected" 2>/dev/null; then exit 1; fi
test ! -e "$trial/rejected/slack_bot_token"
git init -q "$trial/checkout"
if place "$trial/checkout/settings" >/dev/null; then exit 1; fi
cp .gitignore "$trial/checkout/"
place "$trial/checkout/settings" >/dev/null
git -C "$trial/checkout" check-ignore -q settings/slack_bot_token
git -C "$trial/checkout" check-ignore -q settings/slack-bot-token
unset secret log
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
  docker compose --env-file /dev/null -p "audit-test-$$" -f "$trial/compose.yaml" -f "$trial/compose.test.yaml" \
    run --no-deps --pull never -T --rm "$@"
}
# Prepare only the temporary input/settings mounts. Both are read-only on the worker.
docker run --rm --network none --read-only --user "$LOCAL_UID:$LOCAL_GID" \
  -i --mount "type=bind,src=$AUDIT_INPUT_DIR,dst=/trial/input" \
  --mount "type=bind,src=$AUDIT_SETTINGS_DIR,dst=/trial/settings" -v "$PWD/tests:/app/tests:ro" \
  -e PYTHONPATH=/app:/app/tests --entrypoint python "$AUDIT_TEST_IMAGE" - <<'PY'
from pathlib import Path
from test_audit_worker import CONFIG, live, write_xml
master = Path("/trial/input/masters/mailFilters_v1.0.0_master.xml")
write_xml(master, [{"from": "ads@example.invalid", "label": "Action/Delete"}])
live.d.save_json(master.parent.parent / "run_plan.json",
                 {"account": CONFIG["expected_email"], "target_sha256": live.d.file_hash(master)})
live.d.save_json(Path("/trial/settings/schedule.json"), CONFIG)
PY
run_worker audit-worker --help >/dev/null
if AUDIT_MASTER_FILE="$AUDIT_INPUT_DIR" run_worker audit-worker --help >/dev/null 2>&1; then
  echo 'A directory was accepted as a Master file' >&2
  exit 1
fi
(
unset AUDIT_INPUT_DIR
run_worker --entrypoint python audit-worker - <<'PY'
import os
from pathlib import Path
mounts = {line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()}
for directory, allowed in (("/input", {"master.xml", "run_plan.json", "message_token.json"}),
                           ("/settings", {"schedule.json"})):
    paths = list(Path(directory).iterdir())
    assert directory not in mounts
    assert {p.name for p in paths} == allowed, "unexpected worker inputs"
    assert all(str(p) in mounts and p.is_file() and os.statvfs(p).f_flag & os.ST_RDONLY for p in paths)
assert not Path("/app/local/token.json").exists()
PY
)
# Simulate the deadline, a restart with the original state and a device move.
check_tick() {
  run_worker --entrypoint python -e "TZ=$1" audit-worker - "$2" "$3" "$4" <<'PY'
from datetime import datetime
import os
import sys
from test_audit_worker import FakeGmail, mock_slack, patch, live, worker
assert os.environ["AUDIT_TIME_JST"] == "07:00"
assert os.environ["AUDIT_ENABLED"] == "false"
assert "AUDIT_SLACK_TOKEN_FILE" not in os.environ
assert not (worker.SETTINGS / "slack_bot_token").exists()
assert str(worker.BOT_TOKEN) == "/run/secrets/slack_bot_token"
assert worker.BOT_TOKEN.stat().st_mode & 0o777 == 0o600
assert os.statvfs(worker.BOT_TOKEN).f_flag & os.ST_RDONLY
assert os.environ["AUDIT_SLACK_CHANNEL"] == "C0CME3RHG2D"
now = datetime.fromisoformat(sys.argv[1]).astimezone()
with mock_slack() as posts, patch.object(live, "reader", return_value=FakeGmail()) as auth, patch("time.sleep"):
    assert worker.cycle(lambda: now) == sys.argv[2]
    assert len(posts) == auth.call_count == int(sys.argv[3])
    if posts:
        from scripts import audit_schedule as schedule
        week = schedule.due(now, worker.settings(worker.SETTINGS / "schedule.json"))
        state = schedule.status(worker.STATE, week)
        assert state.phase == "sent" and state.audit_id and state.attempt_id
        assert f"監査ID {state.audit_id} ／ 試行ID {state.attempt_id}" in posts[0]["text"]
        assert posts[0]["channel"] == "C0CME3RHG2D"
        assert "追加候補 2件" in posts[0]["text"]
        assert "07:00 JST" in posts[0]["text"]
    print(os.environ["TZ"], sys.argv[2], "mock notifications", len(posts))
PY
}
check_tick UTC 2026-12-27T21:59:59Z pending 0
check_tick UTC 2026-12-27T22:00:00Z sent 1
check_tick Asia/Tokyo 2026-12-28T07:01:00+09:00 sent 0
cp -R "$AUDIT_STATE_DIR" "$trial/migrated"
export AUDIT_STATE_DIR="$trial/migrated"
# A different device gets an independently provisioned file, not a state copy.
mv "$shared" "$trial/old-device"
mkdir "$trial/other-device"
export AUDIT_SLACK_TOKEN_FILE="$trial/other-device/slack-bot-token"
printf 'xoxb-synthetic-%s-%s\n' "$RANDOM" "$RANDOM" > "$AUDIT_SLACK_TOKEN_FILE"
check_tick America/Los_Angeles 2026-12-27T14:02:00-08:00 sent 0
check_tick America/Los_Angeles 2027-01-03T14:00:00-08:00 sent 1
