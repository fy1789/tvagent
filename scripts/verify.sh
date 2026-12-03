#!/usr/bin/env bash
# Post-deploy self-check. Run on the host or from Windows via ssh.
set -uo pipefail

require_online=false
case "${1:-}" in
  '') ;;
  --require-online) require_online=true; shift ;;
  -h|--help) printf 'Usage: %s [--require-online]\n' "$0"; exit 0 ;;
esac
if [ "$#" -ne 0 ]; then
  printf 'Usage: %s [--require-online]\n' "$0" >&2
  exit 2
fi

base="${BASE:-http://127.0.0.1:8666}"
base="${base%/}"
token="${TVAGENT_API_TOKEN-}"
if [ -z "${TVAGENT_API_TOKEN+x}" ] && [ "$base" = http://127.0.0.1:8666 ]; then
  token=$(docker exec tvagent sh -c 'printf "%s" "${TVAGENT_API_TOKEN:-}"' 2>/dev/null) || token=""
fi
auth=()
[ -n "$token" ] && auth=(-H "Authorization: Bearer $token")

body=$(mktemp) || exit 1
trap 'rm -f -- "$body"' EXIT

check() {
  local label="$1" path="$2" code
  shift 2
  if code=$(curl -sS --connect-timeout 3 --max-time 35 -o "$body" -w '%{http_code}' "$@" "$base$path") &&
    [ "$code" = 200 ]; then
    printf '  ok   %-14s HTTP %s\n' "$label" "$code"
    return 0
  fi
  printf '  FAIL %-14s HTTP %s\n' "$label" "${code:-000}" >&2
  return 1
}

read_health() {
  python3 -c '
import json
import sys

try:
    health = json.load(sys.stdin)
    adb_server = health["adb_server"]
    reason = health["device"]["reason"]
    if not isinstance(adb_server, bool) or not isinstance(reason, str):
        raise ValueError("unexpected field type")
except (KeyError, TypeError, ValueError) as exc:
    sys.exit(f"Invalid health response: {exc}")

if not adb_server:
    print("adb_down")
elif reason == "starting":
    print("starting")
else:
    print("ready")
' < "$body"
}

read_online() {
  python3 -c '
import json
import sys

try:
    status = json.load(sys.stdin)
    value = status["online"]
    if not isinstance(value, bool):
        raise ValueError("expected a boolean")
    if not value and status.get("reason", "").startswith(("state=", "probe error:")):
        sys.exit("Device connection failed: " + status["reason"])
    print("true" if value else "false")
except (KeyError, TypeError, ValueError) as exc:
    sys.exit(f"Invalid status response: {exc}")
' < "$body"
}

printf '== endpoints (%s)\n' "$base"
check healthz /healthz --retry 5 --retry-connrefused --retry-max-time 15 || exit 1
check index / || exit 1
for attempt in {1..10}; do
  check health /api/health "${auth[@]}" || exit 1
  health=$(read_health) || exit 1
  [ "$health" != starting ] && break
  [ "$attempt" -lt 10 ] && sleep 1
done
if [ "$health" = starting ]; then
  printf '  FAIL TV probe did not start\n' >&2
  exit 1
fi
if [ "$health" = adb_down ]; then
  printf '  FAIL ADB server unreachable\n' >&2
  exit 1
fi
printf '  ok   ADB server\n'

check sources /api/sources "${auth[@]}" || exit 1
check diagnose /api/diagnose "${auth[@]}" || exit 1
check jobs /api/jobs "${auth[@]}" || exit 1
check status /api/status "${auth[@]}" || exit 1
online=$(read_online) || exit 1
if [ "$online" = false ]; then
  if [ "$require_online" = true ]; then
    printf '  FAIL TV offline (--require-online)\n' >&2
    exit 1
  fi
  printf '  SKIP TV offline: apps and screenshot\n'
  exit 0
fi

fail=0
check apps /api/apps "${auth[@]}" || fail=1
if check screenshot '/api/screenshot?fresh=true' "${auth[@]}"; then
  size=$(wc -c < "$body")
  if [ "$size" -gt 1000 ]; then
    printf '  ok   screenshot     %s bytes\n' "$size"
  else
    printf '  FAIL screenshot     %s bytes\n' "$size" >&2
    fail=1
  fi
else
  fail=1
fi
exit "$fail"
