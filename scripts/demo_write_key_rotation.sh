#!/usr/bin/env bash
# Reproducible end-to-end demonstration of overlap-aware write-key rotation.
#
# It starts the real Django service, logs in with two independent cookie
# jars (two browser windows), rotates the project write key through the same
# settings/JSON workflow used by the UI, calls the public API with the old and
# new keys, completes the rotation, and re-reads the settings page from the
# second window.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PORT="${PORT:-18080}"
HOST="${HOST:-127.0.0.1}"
BASE_URL="http://${HOST}:${PORT}"
DEMO_DIR="${DEMO_DIR:-/tmp/healthchecks-rotation-demo}"
ARTIFACT_DIR="${ARTIFACT_DIR:-$ROOT/artifacts}"
DB_PATH="${DB_PATH:-$DEMO_DIR/rotation-demo.sqlite3}"
EMAIL="rotation-demo@example.test"
PASSWORD="rotation-demo-password"

mkdir -p "$DEMO_DIR" "$ARTIFACT_DIR"
export DB_NAME="$DB_PATH"
export SECRET_KEY="${SECRET_KEY:-rotation-demo-secret-key}"
export DEBUG="${DEBUG:-True}"

# A fresh demo database makes the transcript deterministic. Set KEEP_DB=1 to
# reuse an existing demo database.
if [[ "${KEEP_DB:-0}" != "1" && -e "$DB_PATH" ]]; then
    rm -f "$DB_PATH"
fi

log() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$DEMO_DIR/transcript.log"; }

log "Applying migrations"
python3 manage.py migrate --noinput >"$DEMO_DIR/migrate.log" 2>&1

log "Seeding demo user, project, and initial write key"
ART_DIR="$DEMO_DIR" EMAIL="$EMAIL" PASSWORD="$PASSWORD" python3 manage.py shell <<'PY'
import json
import os
from pathlib import Path

from django.contrib.auth.models import User

from hc.accounts.models import Profile, Project

email = os.environ["EMAIL"]
password = os.environ["PASSWORD"]
user, _ = User.objects.get_or_create(
    username="rotation-demo", defaults={"email": email}
)
user.email = email
user.set_password(password)
user.is_active = True
user.save()
Profile.objects.get_or_create(user=user)

project = Project.objects.filter(owner=user).first()
if project is None:
    project = Project(owner=user, name="Rotation Demo", badge_key="rotation-demo")
project.name = "Rotation Demo"
project.save()
old_key = project.set_api_key()
project.save()

state = {
    "project_code": str(project.code),
    "old_key": old_key,
    "email": email,
    "password": password,
}
Path(os.environ["ART_DIR"], "state.json").write_text(
    json.dumps(state, indent=2), encoding="utf-8"
)
print(json.dumps(state, indent=2))
PY

PROJECT_CODE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["project_code"])' "$DEMO_DIR/state.json")"
OLD_KEY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["old_key"])' "$DEMO_DIR/state.json")"

log "Starting Django service on $BASE_URL"
python3 manage.py runserver "$HOST:$PORT" --noreload >"$DEMO_DIR/server.log" 2>&1 &
SERVER_PID=$!
cleanup() {
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 80); do
    if curl -fsS "$BASE_URL/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.25
done
curl -fsS "$BASE_URL/health" >/dev/null

WINDOW_1="$(mktemp)"
WINDOW_2="$(mktemp)"
trap 'rm -f "$WINDOW_1" "$WINDOW_2"; cleanup' EXIT INT TERM

login_window() {
    local jar="$1" label="$2"
    curl -sS -c "$jar" "$BASE_URL/accounts/login/" -o "$DEMO_DIR/login-${label}.html"
    local csrf
    csrf="$(awk '$6 == "csrftoken" { print $7; exit }' "$jar")"
    local status
    status="$(curl -sS -b "$jar" -c "$jar" -X POST "$BASE_URL/accounts/login/" \
        -H "Referer: $BASE_URL/accounts/login/" \
        --data-urlencode "csrfmiddlewaretoken=$csrf" \
        --data-urlencode "action=login" \
        --data-urlencode "email=$EMAIL" \
        --data-urlencode "password=$PASSWORD" \
        -o "$DEMO_DIR/login-${label}-post.html" -w '%{http_code}')"
    echo "login_${label}_status=$status" | tee -a "$DEMO_DIR/transcript.log" >&2
    echo "$csrf"
}

CSRF_1="$(login_window "$WINDOW_1" "window1")"
login_window "$WINDOW_2" "window2" >/dev/null

api_post() {
    local name="$1" key="$2" payload="$3"
    local status
    status="$(curl -sS -o "$DEMO_DIR/${name}.json" -w '%{http_code}' \
        -X POST "$BASE_URL/api/v2/checks/" \
        -H "X-Api-Key: $key" \
        -H "Content-Type: application/json" \
        --data "$payload")"
    printf '%s=%s\n' "$name" "$status" | tee -a "$DEMO_DIR/transcript.log"
}

log "Baseline call with the original write key"
api_post "old-before-rotation" "$OLD_KEY" '{"name":"Old deployment before rotation"}'

log "Starting one overlap rotation from the authenticated settings workflow API"
curl -sS -b "$WINDOW_1" -c "$WINDOW_1" -X POST \
    "$BASE_URL/projects/$PROJECT_CODE/api-keys/write/rotate/" \
    -H "Content-Type: application/json" \
    -H "X-CSRFToken: $CSRF_1" \
    -H "Referer: $BASE_URL/projects/$PROJECT_CODE/settings/" \
    --data '{"overlap_seconds":300}' \
    -o "$DEMO_DIR/rotate.json"
python3 -m json.tool "$DEMO_DIR/rotate.json" | tee "$DEMO_DIR/rotate.pretty.json"
NEW_KEY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["new_key"])' "$DEMO_DIR/rotate.json")"
ROTATION_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["rotation"]["id"])' "$DEMO_DIR/rotate.json")"
NEW_PREFIX="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["rotation"]["new_key_prefix"])' "$DEMO_DIR/rotate.json")"

log "Overlap calls: old key header, old key request body, new key header"
api_post "old-overlap-header" "$OLD_KEY" '{"name":"Old deployment during overlap"}'
curl -sS -o "$DEMO_DIR/old-overlap-body.json" -w 'old_overlap_body=%{http_code}\n' \
    -X POST "$BASE_URL/api/v2/checks/" \
    -H "Content-Type: application/json" \
    --data "{\"name\":\"Old body carrier\",\"api_key\":\"$OLD_KEY\"}" | tee -a "$DEMO_DIR/transcript.log"
api_post "new-overlap-header" "$NEW_KEY" '{"name":"New deployment during overlap"}'

log "Second browser window reads the same pending rotation from settings"
curl -sS -b "$WINDOW_2" \
    "$BASE_URL/projects/$PROJECT_CODE/settings/?show_api_keys=1" \
    -o "$DEMO_DIR/settings-overlap-window2.html"
grep -q 'id="write-key-rotation"' "$DEMO_DIR/settings-overlap-window2.html"
grep -q "Rotation v2 is in overlap" "$DEMO_DIR/settings-overlap-window2.html"
grep -q "$ROTATION_ID" "$DEMO_DIR/settings-overlap-window2.html"
grep -q "hcw_$NEW_PREFIX" "$DEMO_DIR/settings-overlap-window2.html"
echo "window2_overlap_rotation=$ROTATION_ID" | tee -a "$DEMO_DIR/transcript.log"

log "Explicit completion"
curl -sS -b "$WINDOW_1" -c "$WINDOW_1" -X POST \
    "$BASE_URL/projects/$PROJECT_CODE/api-keys/write/complete/" \
    -H "Content-Type: application/json" \
    -H "X-CSRFToken: $CSRF_1" \
    -H "Referer: $BASE_URL/projects/$PROJECT_CODE/settings/" \
    --data "{\"rotation_id\":\"$ROTATION_ID\"}" \
    -o "$DEMO_DIR/complete.json"
python3 -m json.tool "$DEMO_DIR/complete.json" | tee "$DEMO_DIR/complete.pretty.json"

log "Post-completion calls: old key must be 401 in header and body; new key must be 201"
api_post "old-completed-header" "$OLD_KEY" '{"name":"Old after completion"}'
curl -sS -o "$DEMO_DIR/old-completed-body.json" -w 'old_completed_body=%{http_code}\n' \
    -X POST "$BASE_URL/api/v2/checks/" \
    -H "Content-Type: application/json" \
    --data "{\"name\":\"Old body after completion\",\"api_key\":\"$OLD_KEY\"}" | tee -a "$DEMO_DIR/transcript.log"
api_post "new-completed-header" "$NEW_KEY" '{"name":"New after completion"}'

log "Second browser window refreshes and reads the same completed result"
curl -sS -b "$WINDOW_2" \
    "$BASE_URL/projects/$PROJECT_CODE/settings/?show_api_keys=1" \
    -o "$DEMO_DIR/settings-completed-window2.html"
grep -q "Rotation v2 completed" "$DEMO_DIR/settings-completed-window2.html"
grep -q "The new write key is the only accepted write key" "$DEMO_DIR/settings-completed-window2.html"
echo "window2_completed_rotation=$ROTATION_ID" | tee -a "$DEMO_DIR/transcript.log"

cat "$DEMO_DIR/transcript.log" | tee "$ARTIFACT_DIR/rotation-demo-transcript.txt"
log "Demo succeeded. Evidence: $DEMO_DIR"
