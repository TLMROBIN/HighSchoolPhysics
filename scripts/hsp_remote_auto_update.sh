#!/usr/bin/env bash

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/yub/Documents/trae_projects/HighSchoolPhysics}"
GITHUB_URL="${GITHUB_URL:-https://github.com/TLMROBIN/HighSchoolPhysics.git}"
BRANCH="${BRANCH:-main}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
SERVER_HOST="${SERVER_HOST:-0.0.0.0}"
SERVER_PORT="${SERVER_PORT:-8765}"
SERVER_DB="${SERVER_DB:-data/school.sqlite3}"
SERVER_LOG="${SERVER_LOG:-data/server-auto-update.log}"
PID_FILE="${PID_FILE:-data/server.pid}"
APP_SERVICE="${APP_SERVICE:-highschoolphysics-app.service}"
DOCUMENT_WORKER_SERVICE="${DOCUMENT_WORKER_SERVICE:-highschoolphysics-document-worker.service}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${SERVER_PORT}/}"
FETCH_SECONDS="${FETCH_SECONDS:-45}"
SERVICE_SECONDS="${SERVICE_SECONDS:-30}"
READY_SECONDS="${READY_SECONDS:-75}"
REHEARSAL_ROOT="${HSP_RELEASE_REHEARSAL_ROOT:-}"
STAGE="setup"
ROLLBACK=0
WORKER_UNIT=""
WORKER_SNAPSHOT=""
WORKER_WAS_ACTIVE=0
WORKER_WAS_ENABLED=0
MANAGED=0

LOG_MAX_BYTES="${LOG_MAX_BYTES:-209715200}"
LOG_KEEP_BYTES="${LOG_KEEP_BYTES:-52428800}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S%z')" "$1"
}

rotate_append_log() {
  local file="$1"
  [[ -f "$file" ]] || return 0
  local size
  size="$(stat -c %s "$file" 2>/dev/null || printf '0')"
  [[ "$size" -gt "$LOG_MAX_BYTES" ]] || return 0
  # systemd keeps these logs open with O_APPEND; truncating in place keeps
  # the fd valid, whereas mv would strand new writes on the old inode.
  local tmp="${file}.rotate-tmp"
  if tail -c "$LOG_KEEP_BYTES" "$file" > "$tmp" && cat "$tmp" > "$file"; then
    rm -f "$tmp"
    log "rotated ${file} (${size} bytes -> kept last ${LOG_KEEP_BYTES} bytes)"
  else
    rm -f "$tmp"
    log "WARN: failed to rotate ${file}"
  fi
}

rotate_service_logs() {
  rotate_append_log "data/server-systemd.log"
  rotate_append_log "data/server-systemd.err.log"
}

fail() {
  log "FAIL: $1" >&2
  exit 1
}

managed_service_available() {
  [[ "$MANAGED" == "1" ]]
}

document_worker_service_available() {
  [[ -z "$REHEARSAL_ROOT" ]] && command -v systemctl >/dev/null && \
    bounded "$SERVICE_SECONDS" systemctl --user cat "$DOCUMENT_WORKER_SERVICE" >/dev/null 2>&1
}

stop_document_worker() {
  if document_worker_service_available && systemctl --user is-active --quiet "$DOCUMENT_WORKER_SERVICE"; then
    log "stopping document worker before checkout update"
    bounded "$SERVICE_SECONDS" systemctl --user stop "$DOCUMENT_WORKER_SERVICE"
  fi
}

sync_document_worker() {
  local unit_source unit_target unit_changed=0
  unit_source="$PROJECT_DIR/scripts/systemd/$DOCUMENT_WORKER_SERVICE"
  unit_target="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$DOCUMENT_WORKER_SERVICE"
  [[ -f "$unit_source" ]] || fail "document worker unit is missing from the updated checkout"
  mkdir -p "$(dirname "$unit_target")"
  if ! cmp -s "$unit_source" "$unit_target"; then
    install -m 0644 "$unit_source" "$unit_target"
    unit_changed=1
    bounded "$SERVICE_SECONDS" systemctl --user daemon-reload
  fi

  bounded "$SERVICE_SECONDS" systemctl --user enable "$DOCUMENT_WORKER_SERVICE" >/dev/null
  if [[ "$unit_changed" == "1" || "$1" == "1" ]]; then
    if document_worker_service_available && systemctl --user is-active --quiet "$DOCUMENT_WORKER_SERVICE"; then
      bounded "$SERVICE_SECONDS" systemctl --user restart "$DOCUMENT_WORKER_SERVICE"
    else
      bounded "$SERVICE_SECONDS" systemctl --user start "$DOCUMENT_WORKER_SERVICE"
    fi
  elif ! systemctl --user is-active --quiet "$DOCUMENT_WORKER_SERVICE"; then
    bounded "$SERVICE_SECONDS" systemctl --user start "$DOCUMENT_WORKER_SERVICE"
  fi
  systemctl --user is-active --quiet "$DOCUMENT_WORKER_SERVICE" || fail "document worker did not become active"
  log "document worker is active"
}

recorded_server_pid() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid command
  read -r pid < "$PID_FILE"
  [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]] || return 1
  command="$(ps -p "$pid" -o args= 2>/dev/null)" || return 1
  [[ " $command " == *" -m highschoolphysics.server "* && " $command " == *" --port $SERVER_PORT "* ]] || return 1
  printf '%s\n' "$pid"
}

stop_server() {
  if managed_service_available; then
    bounded "$SERVICE_SECONDS" systemctl --user stop "$APP_SERVICE"
    return
  fi
  local pid stop_deadline
  if pid="$(recorded_server_pid)"; then
    log "stopping recorded app process"
    kill "$pid"
    stop_deadline=$((SECONDS + SERVICE_SECONDS))
    while recorded_server_pid >/dev/null; do
      [[ "$SECONDS" -lt "$stop_deadline" ]] || return 1
      sleep 0.25
    done
  fi
  rm -f "$PID_FILE"
}

start_server() {
  if managed_service_available; then
    log "starting managed service ${APP_SERVICE}"
    bounded "$SERVICE_SECONDS" systemctl --user start "$APP_SERVICE"
    return
  fi
  mkdir -p "$(dirname "$SERVER_LOG")"
  log "starting server on ${SERVER_HOST}:${SERVER_PORT} db=${SERVER_DB}"
  nohup "$PYTHON_BIN" -m highschoolphysics.server \
    --host "$SERVER_HOST" \
    --port "$SERVER_PORT" \
    --db "$SERVER_DB" \
    >> "$SERVER_LOG" 2>&1 < /dev/null &
  printf '%s\n' "$!" > "$PID_FILE"
}

bounded() {
  "$PYTHON_BIN" "$HELPER" command "$@"
}

wait_for_health() {
  local seconds="${3:-$READY_SECONDS}"
  bounded "$((seconds + 2))" "$PYTHON_BIN" "$HELPER" ready "$seconds" "$HEALTH_URL" "$1" "$2"
}

validate_rehearsal() {
  local parent source
  [[ -z "$REHEARSAL_ROOT" ]] && return 0
  parent="$(cd "$REHEARSAL_ROOT" && pwd -P)"
  source="$(cd "$GITHUB_URL" && pwd -P)"
  [[ -f "$parent/.hsp-release-rehearsal" && "$(pwd -P)" == "$parent/app" && "$source" == "$parent/source" &&
     "$SERVER_HOST" == "127.0.0.1" && "$HEALTH_URL" == "http://127.0.0.1:${SERVER_PORT}/" &&
     "$SERVER_DB" == "data/rehearsal.sqlite3" && "$SERVER_LOG" == "data/rehearsal.log" &&
     "$PID_FILE" == "data/rehearsal.pid" && ! -L data && ! -L "$SERVER_DB" &&
     ! -L "$SERVER_LOG" && ! -L "$PID_FILE" ]] || fail "unsafe rehearsal paths or address"
  # Use only the canonical on-disk fixture path. No URL, remote helper or gateway.
  GITHUB_URL="$source"
  export GIT_ALLOW_PROTOCOL=file
}

snapshot_worker_unit() {
  [[ "$MANAGED" == "1" ]] || return 0
  WORKER_UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$DOCUMENT_WORKER_SERVICE"
  if [[ -f "$WORKER_UNIT" ]]; then
    WORKER_SNAPSHOT="$UPDATE_STATE/worker.service"
    cp "$WORKER_UNIT" "$WORKER_SNAPSHOT"
  fi
  if systemctl --user is-active --quiet "$DOCUMENT_WORKER_SERVICE"; then WORKER_WAS_ACTIVE=1; fi
  if systemctl --user is-enabled --quiet "$DOCUMENT_WORKER_SERVICE"; then WORKER_WAS_ENABLED=1; fi
}

restore_previous() {
  local bad=0
  log "restoring previous checkout ${BEFORE}; database files are preserved"
  stop_server || bad=1
  if managed_service_available; then stop_document_worker || bad=1; fi
  bounded "$SERVICE_SECONDS" git reset --keep "$BEFORE" || return 1
  if [[ -n "$WORKER_UNIT" ]]; then
    if [[ "$WORKER_WAS_ENABLED" == "0" ]]; then
      bounded "$SERVICE_SECONDS" systemctl --user disable "$DOCUMENT_WORKER_SERVICE" >/dev/null 2>&1 || true
    fi
    if [[ -n "$WORKER_SNAPSHOT" ]]; then
      install -m 0644 "$WORKER_SNAPSHOT" "$WORKER_UNIT" || bad=1
    else
      rm -f "$WORKER_UNIT" || bad=1
    fi
    bounded "$SERVICE_SECONDS" systemctl --user daemon-reload || bad=1
  fi
  start_server && wait_for_health "$BEFORE" 1 || bad=1
  if [[ "$WORKER_WAS_ACTIVE" == "1" ]]; then
    bounded "$SERVICE_SECONDS" systemctl --user start "$DOCUMENT_WORKER_SERVICE" || bad=1
  fi
  return "$bad"
}

finish() {
  local status="$?"
  trap - EXIT INT TERM
  if [[ "$status" != "0" ]]; then
    log "FAIL: stage=${STAGE}; retry the entry after service recovery" >&2
    if [[ "$ROLLBACK" == "1" ]]; then
      if restore_previous; then
        log "rollback restored the previous app release"
      else
        log "FAIL: rollback incomplete; inspect previous release and verify the database without overwriting it" >&2
      fi
    fi
  fi
  rm -rf "$UPDATE_STATE"
  rmdir "$UPDATE_LOCK" || true
  exit "$status"
}

main() {
  cd "$PROJECT_DIR"
  validate_rehearsal
  [[ "$FETCH_SECONDS" =~ ^[1-9][0-9]*$ && "$SERVICE_SECONDS" =~ ^[1-9][0-9]*$ && "$READY_SECONDS" =~ ^[1-9][0-9]*$ ]] || fail "stage limits must be positive seconds"
  [[ -z "$(git status --porcelain --untracked-files=no)" ]] || fail "tracked checkout has local edits"
  mkdir -p data
  UPDATE_LOCK="data/.auto-update-lock"
  mkdir "$UPDATE_LOCK" || fail "another update owns the local lock"
  UPDATE_STATE="$(mktemp -d "data/.auto-update.XXXXXXXX")" || { rmdir "$UPDATE_LOCK"; return 1; }
  trap finish EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  HELPER="$(pwd -P)/$UPDATE_STATE/probe.py"
  cp scripts/hsp_release_probe.py "$HELPER"
  if [[ -z "$REHEARSAL_ROOT" ]] && command -v systemctl >/dev/null && \
     bounded "$SERVICE_SECONDS" systemctl --user cat "$APP_SERVICE" >/dev/null 2>&1; then
    MANAGED=1
  fi
  rotate_service_logs

  local after changed=0 restart=0
  BEFORE="$(git rev-parse HEAD)"
  STAGE="fetch"
  log "stage=${STAGE} current=${BEFORE}"
  bounded "$FETCH_SECONDS" env GIT_TERMINAL_PROMPT=0 git fetch --prune "$GITHUB_URL" \
    "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"
  after="$(git rev-parse "refs/remotes/origin/${BRANCH}")"
  if [[ "$BEFORE" != "$after" ]]; then
    changed=1
    restart=1
    STAGE="checkout"
    snapshot_worker_unit
    ROLLBACK=1
    if managed_service_available; then stop_document_worker; fi
    log "stage=${STAGE} candidate=${after}"
    bounded "$SERVICE_SECONDS" git reset --keep "$after"
  elif managed_service_available; then
    if ! systemctl --user is-active --quiet "$APP_SERVICE"; then restart=1; fi
  elif ! recorded_server_pid >/dev/null; then
    restart=1
  fi

  if [[ "$restart" == "0" ]] && ! wait_for_health "$after" 0 2; then
    log "active app failed the revision readiness probe; restarting it once"
    restart=1
  fi

  if [[ "$restart" == "1" ]]; then
    STAGE="restart"
    log "stage=${STAGE}"
    stop_server
    start_server
  fi

  STAGE="readiness"
  log "stage=${STAGE}"
  wait_for_health "$after" 0
  if managed_service_available; then
    STAGE="document_worker"
    sync_document_worker "$changed"
  fi
  ROLLBACK=0
  log "auto-update complete"
}

main "$@"
