#!/usr/bin/env bash
# End-to-end test: the release binary against fake Alertmanager, Grafana and
# Zabbix servers, checked through its API, its SSE stream and a real browser.
#
#   tests/e2e/run.sh
#
# Needs python3 (standard library only) and curl. The browser part needs
# Node 22 and Chrome or Chromium; without them it is skipped, unless
# E2E_REQUIRE_BROWSER=1, as in CI.
#
# Environment:
#   E2E_BIN              binary to test (default: cargo build --release)
#   CHROME               browser binary (default: first found in PATH)
#   E2E_BASE_PORT        first of the ports used, up to +20 (default: 19100)
#   E2E_REQUIRE_BROWSER  1 to fail instead of skipping the browser part
#   E2E_SCREENSHOTS      directory to save the browser's screenshots in
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
BASE="${E2E_BASE_PORT:-19100}"
PORT=$((BASE + 10))
WORK="$(mktemp -d)"
PIDS=()
FAILED=0

cleanup() {
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

step() { printf '\n── %s\n' "$*"; }
fail() { echo "FAIL $*"; FAILED=1; }

wait_http() { # url, seconds
  for _ in $(seq $(($2 * 4))); do
    curl -sf -o /dev/null "$1" && return 0
    sleep 0.25
  done
  return 1
}

start_alertview() { # config file, log file
  "$BIN" "$1" >"$2" 2>&1 &
  AV_PID=$!
  PIDS+=("$AV_PID")
  if ! wait_http "http://127.0.0.1:$PORT/health" 15; then
    echo "AlertView did not start:"; cat "$2"; exit 1
  fi
}

show_log_on_failure() {
  if [ "$FAILED" -ne 0 ]; then
    echo; echo "── AlertView log ($1)"; sed 's/\x1b\[[0-9;]*m//g' "$1" | tail -40
  fi
}

if [ -n "${E2E_BIN:-}" ]; then
  BIN="$E2E_BIN"
else
  step "build"
  (cd "$ROOT" && cargo build --release --locked)
  BIN="$ROOT/target/release/alertview"
fi

step "fake sources on ports $BASE-$((BASE + 3))"
python3 -I "$HERE/fakes.py" "$BASE" &
PIDS+=($!)
wait_http "http://127.0.0.1:$BASE/" 10 || { echo "fake sources did not start"; exit 1; }

# A ConfigMap as the kubelet mounts it: config.yaml -> ..data/config.yaml, and
# ..data a symlink to a versioned directory that each update replaces.
CM="$WORK/configmap"
mkdir -p "$CM/..v1"
cat >"$CM/..v1/config.yaml" <<EOF
port: $PORT
refresh_interval: 2
config_watch_method: inotify
sources:
  - name: "AM"
    type: alertmanager
    url: "http://127.0.0.1:$((BASE + 1))"
    basic_auth: {username: admin, password: secret}
    retry_policy: {max_retries: 0}
  - name: "Grafana"
    type: grafana
    url: "http://127.0.0.1:$((BASE + 2))"
    bearer_token: "graf-token"
    retry_policy: {max_retries: 0}
  - name: "Zabbix"
    type: zabbix
    url: "http://127.0.0.1:$((BASE + 3))/zabbix"
    bearer_token: "zbx-token"
    retry_policy: {max_retries: 0}
EOF
ln -s ..v1 "$CM/..data"
ln -s ..data/config.yaml "$CM/config.yaml"

step "AlertView on port $PORT (inotify)"
start_alertview "$CM/config.yaml" "$WORK/inotify.log"

step "browser"
CHROME="${CHROME:-$(command -v google-chrome chromium chromium-browser 2>/dev/null | head -1 || true)}"
if [ -n "$CHROME" ] && command -v node >/dev/null; then
  [ -n "${E2E_SCREENSHOTS:-}" ] && mkdir -p "$E2E_SCREENSHOTS"
  node "$HERE/ui.mjs" "$CHROME" "$BASE" "${E2E_SCREENSHOTS:-}" || FAILED=1
elif [ "${E2E_REQUIRE_BROWSER:-0}" = 1 ]; then
  fail "no Chrome/Chromium or Node found, and E2E_REQUIRE_BROWSER=1"
else
  echo "SKIP no Chrome/Chromium or Node found (set CHROME to a browser binary)"
fi

step "API, SSE and config reloads"
python3 -I "$HERE/scenario.py" "$BASE" "$CM" || FAILED=1

step "shutdown"
# A watcher loop that never returned once made the runtime wait forever here.
kill -TERM "$AV_PID"
STATUS=0
for _ in $(seq 20); do kill -0 "$AV_PID" 2>/dev/null || break; sleep 0.25; done
if kill -0 "$AV_PID" 2>/dev/null; then
  fail "still running 5 s after SIGTERM"
  kill -KILL "$AV_PID" 2>/dev/null || true
else
  wait "$AV_PID" || STATUS=$?
  [ "$STATUS" -eq 0 ] && echo "PASS SIGTERM: exits within 5 s, status 0" || fail "SIGTERM: exit status $STATUS"
fi
show_log_on_failure "$WORK/inotify.log"

step "AlertView on port $PORT (polling, the default)"
sed -e 's/^config_watch_method: inotify$/config_watch_method: polling\nconfig_poll_interval: 1/' \
  "$CM/..v1/config.yaml" >"$WORK/polling.yaml"
start_alertview "$WORK/polling.yaml" "$WORK/polling.log"
sed -i 's/^refresh_interval: 2$/refresh_interval: 4/' "$WORK/polling.yaml"
RELOADED=0
for _ in $(seq 20); do
  curl -sf "http://127.0.0.1:$PORT/api/alerts" | grep -q '"refresh_interval":4' && { RELOADED=1; break; }
  sleep 0.25
done
[ "$RELOADED" = 1 ] && echo "PASS polling: an in-place edit reloads" || fail "polling: the edit was not reloaded"
show_log_on_failure "$WORK/polling.log"

echo
if [ "$FAILED" -ne 0 ]; then echo "end-to-end: FAILED"; exit 1; fi
echo "end-to-end: all checks passed"
