#!/usr/bin/env bash
# Prove the Challenge 7 pipeline end to end:
#   PostgreSQL change -> Debezium -> Kafka -> Flow 1 Bronze + Flow 2 Silver
#
#   ./verify.sh
#
# Runs INSERT, UPDATE and DELETE against the CDC demo schema and asserts that the
# Delta lakehouse reflects each one. Flow 1 (Python) is re-run after every
# operation; Flow 2 (Spark) runs once at the end over the accumulated Bronze.
set -uo pipefail

# Git Bash on Windows rewrites /app/... into C:/Program Files/Git/app/...
export MSYS_NO_PATHCONV=1

cd "$(dirname "$0")"

COMPOSE="docker compose -f docker-compose.lakehouse.yaml"
PSQL="docker exec cdc-postgres psql -U cdcuser -d db_cdc -t -A -c"
EMAIL="lakehouse.demo@example.com"
PASS=0
FAIL=0

pass() { printf '\033[0;32mPASS\033[0m %s\n' "$1"; PASS=$((PASS + 1)); }
fail() { printf '\033[0;31mFAIL\033[0m %s\n' "$1"; FAIL=$((FAIL + 1)); }
step() { printf '\n=== %s ===\n' "$1"; }

# run_in <image-service> <script> <args...> - run a helper inside the flow1 image
run_in() {
  local service="$1" script="$2"
  shift 2
  $COMPOSE run --rm --entrypoint python "$service" "$script" "$@" 2>&1
}

# assert <args...> - assert against Silver, recording pass/fail
assert_silver() {
  local output status
  output=$(run_in flow1-bronze /app/verify_silver.py "$@")
  status=$?
  while IFS= read -r line; do
    case "$line" in
      PASS*) pass "${line#PASS }" ;;
      FAIL*) fail "${line#FAIL }" ;;
    esac
  done <<< "$output"
  [ "$status" -eq 0 ] || true
}

ingest_flow1() {
  $COMPOSE run --rm -e RUN_SECONDS=20 flow1-bronze 2>&1 \
    | grep -E "BULK ok|stopped|Traceback" || true
}

step "0. prerequisites"
if docker ps --format '{{.Names}}' | grep -qx cdc-kafka; then
  pass "cdc-kafka running"
else
  fail "cdc-kafka not running (start deployment/cdc first)"
  exit 1
fi
if curl -fsS http://localhost:8083/connectors/pg-orders-source/status 2>/dev/null \
     | grep -q '"state":"RUNNING"'; then
  pass "Debezium connector RUNNING"
else
  fail "Debezium connector not RUNNING"
fi

step "1. clean slate"
$PSQL "DELETE FROM customers WHERE email = '$EMAIL';" >/dev/null
ingest_flow1 >/dev/null
BASE=$($PSQL "SELECT count(*) FROM customers;")
echo "  customers in PostgreSQL: $BASE"

step "2. INSERT -> Kafka -> Flow 1 Bronze"
ID=$($PSQL "INSERT INTO customers (full_name, email, phone)
            VALUES ('Lakehouse Demo', '$EMAIL', '+855 12 777 777')
            RETURNING id;" | head -1)
echo "  new customer id: $ID"
ingest_flow1
assert_silver --bronze-latest-op customers "$ID" c
NEW=$($PSQL "SELECT count(*) FROM customers;")
if [ "$NEW" = "$((BASE + 1))" ]; then
  pass "PostgreSQL customers $BASE -> $NEW"
else
  fail "PostgreSQL count is $NEW, expected $((BASE + 1))"
fi

step "3. UPDATE -> Flow 1 Bronze -> Flow 2 Silver (same key, no new row)"
$PSQL "UPDATE customers SET status = 'BLOCKED', updated_at = now()
       WHERE id = '$ID';" | sed 's/^/  /'
ingest_flow1
assert_silver --bronze-latest-op customers "$ID" u
$COMPOSE run --rm flow2-spark 2>&1 \
  | grep -E "^bronze:|^silver_|Traceback|ERROR" | sed 's/^/  /' || true
assert_silver --present customers "$EMAIL"
assert_silver --field customers "$EMAIL" "status=BLOCKED"
AFTER_UPDATE=$($PSQL "SELECT count(*) FROM customers;")
if [ "$AFTER_UPDATE" = "$NEW" ]; then
  pass "UPDATE did not add a row (still $AFTER_UPDATE)"
else
  fail "UPDATE changed the row count to $AFTER_UPDATE"
fi

step "4. DELETE -> Flow 1 Bronze -> Flow 2 Silver removes the row"
$PSQL "DELETE FROM customers WHERE id = '$ID';" | sed 's/^/  /'
ingest_flow1
assert_silver --bronze-latest-op customers "$ID" d
$COMPOSE run --rm flow2-spark 2>&1 \
  | grep -E "^bronze:|^silver_|Traceback|ERROR" | sed 's/^/  /' || true
assert_silver --absent customers "$EMAIL"

step "5. Bronze + Silver summary"
run_in flow1-bronze /app/inspect_delta.py | grep -vE "^ Container|^$" | sed 's/^/  /'

step "6. final consistency"
PG=$($PSQL "SELECT count(*) FROM customers;")
assert_silver --count customers "$PG"

printf '\n===============================================================\n'
if [ "$FAIL" -eq 0 ] && [ "$PASS" -gt 0 ]; then
  printf '\033[0;32mALL CHECKS PASSED\033[0m - PostgreSQL, Bronze and Silver are in sync.\n'
  printf '  %d assertion(s) passed\n' "$PASS"
else
  printf '\033[0;31m%d CHECK(S) FAILED\033[0m (%d passed)\n' "$FAIL" "$PASS"
fi
printf '===============================================================\n'
[ "$FAIL" -eq 0 ] && [ "$PASS" -gt 0 ]
