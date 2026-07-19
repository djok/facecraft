#!/usr/bin/env bash
# =============================================================================
# Post-deploy verification for the facecraft stack.
#
#   FACECRAFT_KEY=<key> ./verify.sh https://facecraft.vti.bg
#
# The key comes from the environment, NOT from argv: argv is visible in `ps` to
# every user on the host and lands in shell history.
#
# Exits non-zero on the first failed assertion. Run after every deploy and after
# every key rotation.
# =============================================================================
set -uo pipefail

BASE="${1:?usage: FACECRAFT_KEY=<key> verify.sh <base-url>}"
KEY="${FACECRAFT_KEY:-}"
if [ -z "$KEY" ]; then read -rsp 'API key: ' KEY; echo; fi
[ -n "$KEY" ] || { echo 'FATAL: no key supplied (set FACECRAFT_KEY)' >&2; exit 1; }

# NEVER put the real key in a query string, not even to prove it is rejected:
# the tunnel means Cloudflare logs the full URI, and their retention is outside
# your control -- that is the same exposure that makes the OLD key untrustworthy
# and it would burn the NEW one within minutes of minting it. The assertion is
# about the PRESENCE of the parameter, so a dummy exercises the same branch.
DUMMY_QP='not-a-real-key-query-form-must-die'

fail=0
check() { # <label> <expected> <actual>
    if [ "$2" = "$3" ]; then printf '  PASS  %-58s %s\n' "$1" "$3"
    else printf '  FAIL  %-58s expected=%s got=%s\n' "$1" "$2" "$3"; fail=1; fi
}
code() { curl -sS --max-time 30 -o /dev/null -w '%{http_code}' "$@"; }

echo "Verifying $BASE"

# --- probes must stay unauthenticated (they are container healthchecks) -------
check "GET /health without a key"             200 "$(code "$BASE/health")"
check "GET /ready without a key"              200 "$(code "$BASE/ready")"

# --- authentication, and the 401/403 split the client depends on -------------
# unifi-access-ui maps 401 -> "Липсва API ключ" (missing) and 403 -> "Невалиден
# API ключ" (invalid), so these two MUST differ. nginx answers 401 for a missing
# header and defers validity to the app, which answers 403.
check "no key at all -> 401 (missing)"        401 "$(code "$BASE/status")"
check "wrong key -> 403 (invalid)"            403 "$(code -H 'X-API-Key: definitely-not-the-key' "$BASE/status")"
check "correct key -> 200"                    200 "$(code -H "X-API-Key: $KEY" "$BASE/status")"

# --- fix 3: the query-parameter form must be dead, on EVERY path -------------
check "?api_key= rejected on /api/v1"         400 "$(code "$BASE/api/v1/download/x/png?api_key=$DUMMY_QP")"
check "?api_key= rejected on /health"         400 "$(code "$BASE/health?api_key=$DUMMY_QP")"
check "?api_key= rejected on /ready"          400 "$(code "$BASE/ready?api_key=$DUMMY_QP")"
check "?api_key= rejected even with header"   400 "$(code -H "X-API-Key: $KEY" "$BASE/api/v1/download/x/png?api_key=$DUMMY_QP")"
check "?api_key=0 rejected (nginx if edge)"   400 "$(code "$BASE/api/v1/download/x/png?api_key=0")"

# --- a valid key reaches the app (404 = arrived, job simply absent) ----------
VALID_UUID='00000000-0000-4000-8000-000000000000'
check "valid key reaches the app"             404 "$(code -H "X-API-Key: $KEY" "$BASE/api/v1/download/$VALID_UUID/png")"
check "cross-tenant delete is not an oracle"  200 "$(code -X DELETE -H "X-API-Key: $KEY" "$BASE/api/v1/jobs/$VALID_UUID")"

# --- host-side checks --------------------------------------------------------
if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -qx facecraft-proxy; then
    # The config logs to stdout/stderr, so `docker logs` IS the log. There are
    # deliberately no files under /var/log/nginx to grep.
    phits="$(docker logs facecraft-proxy 2>&1 | grep -c -- "$KEY")"
    check "API key absent from proxy logs"    0 "${phits:-0}"

    ahits="$(docker logs facecraft 2>&1 | grep -c -- "$KEY")"
    check "API key absent from app logs"      0 "${ahits:-0}"

    # Regression guard for the single-file-mount blocker: if nginx's stock
    # default.conf is present it wins the default-server election and silently
    # disables everything above.
    dflt="$(docker exec facecraft-proxy sh -c 'ls /etc/nginx/conf.d/default.conf 2>/dev/null | wc -l' | tr -d ' \r')"
    check "nginx default.conf is shadowed"    0 "${dflt:-1}"

    # The reaper must actually be running, not merely configured.
    rhits="$(docker logs facecraft 2>&1 | grep -c 'retention: reaper started')"
    check "retention reaper started"          1 "${rhits:-0}"
fi

echo
if [ "$fail" -eq 0 ]; then echo "All checks passed."; else echo "FAILURES PRESENT -- see above."; fi
exit "$fail"
