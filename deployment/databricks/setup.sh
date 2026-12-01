#!/usr/bin/env bash
# Start the Challenge 7 lakehouse side of the pipeline.
#
#   ./setup.sh              ingest the current Kafka backlog (Flow 1), then Flow 2
#   ./setup.sh --reset      wipe the lakehouse volume + consumer group first
#   ./setup.sh --flow1      only the Python consumer
#   ./setup.sh --no-spark   skip Flow 2 (useful when RAM is tight)
#
# The CDC stack in deployment/cdc must already be running: it owns PostgreSQL,
# Kafka and the Debezium connector.
set -euo pipefail

# Git Bash on Windows rewrites /app/... into C:/Program Files/Git/app/...
export MSYS_NO_PATHCONV=1

cd "$(dirname "$0")"

COMPOSE="docker compose -f docker-compose.lakehouse.yaml"
CONSUMER_GROUP="lakehouse-bronze-flow1"

echo "=== 1/4 checking the CDC stack ======================================="
docker network inspect ite-net >/dev/null 2>&1 || docker network create ite-net >/dev/null
docker ps --format '{{.Names}}' | grep -qx cdc-kafka \
  || { echo "cdc-kafka is not running - start deployment/cdc first (./setup.sh there)"; exit 1; }
docker ps --format '{{.Names}}' | grep -qx cdc-connect \
  || { echo "cdc-connect is not running - start deployment/cdc first"; exit 1; }
echo "  cdc-kafka + cdc-connect are up"

if [ "${1:-}" = "--reset" ]; then
  echo "=== resetting lakehouse volume and consumer group ===================="
  $COMPOSE down -v >/dev/null 2>&1 || true
  docker volume rm databricks_lakehouse-vol >/dev/null 2>&1 || true
  docker exec cdc-kafka /opt/kafka/bin/kafka-consumer-groups.sh \
    --bootstrap-server localhost:9092 --delete --group "$CONSUMER_GROUP" >/dev/null 2>&1 || true
  echo "  reset done"
fi

echo "=== 2/4 building the Flow 1 consumer ================================="
$COMPOSE build flow1-bronze

echo "=== 3/4 Flow 1: Python consumer -> Bronze (Delta) ==================="
$COMPOSE run --rm -e RUN_SECONDS=25 flow1-bronze

if [ "${1:-}" != "--flow1" ] && [ "${2:-}" != "--flow1" ]; then
  if [ "${1:-}" = "--no-spark" ] || [ "${2:-}" = "--no-spark" ]; then
    echo "=== 4/4 Flow 2 skipped (--no-spark) =================================="
  else
    echo "=== 4/4 Flow 2: Spark Structured Streaming -> Bronze + Silver ======="
    echo "  first run downloads the Delta + Kafka jars, this takes a minute"
    $COMPOSE run --rm flow2-spark
  fi
else
  echo "=== 4/4 Flow 2 skipped (--flow1) ====================================="
fi

echo
echo "=== lakehouse contents ==============================================="
$COMPOSE run --rm --entrypoint python flow1-bronze /app/inspect_delta.py || true

cat <<'EOF'

=== ready =============================================================
  Bronze (Flow 1) : /lakehouse/flow1/bronze/cdc_events   (Delta)
  Bronze (Flow 2) : /lakehouse/flow2/bronze/cdc_events   (Delta + checkpoint)
  Silver (Flow 2) : /lakehouse/flow2/silver/{customers,orders,order_items}
  Prove sync      : ./verify.sh
EOF
