#!/usr/bin/env bash
# One-shot setup for the PostgreSQL -> Elasticsearch CDC flow.
#
#   ./setup.sh          start the stack, apply the index template, start CDC
#   ./setup.sh --reset  drop the connector, slot and stored source offsets so
#                       the connector runs a fresh snapshot, then verify it
set -euo pipefail

# Git Bash on Windows rewrites /opt/... into C:/Program Files/Git/opt/...
export MSYS_NO_PATHCONV=1

cd "$(dirname "$0")"

# The compose file joins ite-net as an external network, so it must exist first.
docker network inspect ite-net >/dev/null 2>&1 || docker network create ite-net >/dev/null

ES="http://localhost:9200"
CONNECT="http://localhost:8083"
CONNECTOR_NAME="pg-orders-source"

# topic_end <topic> - total record count (summed end offsets) across partitions
topic_end() {
  docker exec cdc-kafka /opt/kafka/bin/kafka-get-offsets.sh \
      --bootstrap-server localhost:9092 --topic "$1" 2>/dev/null \
    | awk -F: '{s+=$3} END{print s+0}'
}

echo "=== 1/6 starting containers ==========================================="
docker compose up -d

echo "=== 2/6 waiting for PostgreSQL (wal_level=logical) ====================="
for i in $(seq 1 40); do
  if docker exec cdc-postgres pg_isready -U cdcuser -d db_cdc >/dev/null 2>&1; then break; fi
  sleep 2
done
WAL=$(docker exec cdc-postgres psql -U cdcuser -d db_cdc -tAc "SHOW wal_level;")
[ "$WAL" = "logical" ] || { echo "wal_level is '$WAL', expected logical"; exit 1; }
echo "  wal_level=$WAL"

echo "=== 3/6 waiting for Elasticsearch ====================================="
for i in $(seq 1 90); do
  if curl -fsS "$ES/_cluster/health" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "$ES/_cluster/health" >/dev/null || { echo "Elasticsearch not reachable"; exit 1; }
echo "  $(curl -s "$ES" | head -1)"

echo "=== 4/6 applying the index template =================================="
curl -fsS -X PUT "$ES/_index_template/cdc" \
  -H 'Content-Type: application/json' \
  --data-binary "@es/index-template.json" | python -c "import json,sys; print('  ', json.load(sys.stdin))"

echo "=== 5/6 registering the Debezium connector ==========================="
for i in $(seq 1 60); do
  if curl -fsS "$CONNECT/connectors" >/dev/null 2>&1; then break; fi
  sleep 2
done

if [ "${1:-}" = "--reset" ]; then
  echo "  resetting connector state for a fresh snapshot"
  SLOT_NAME=$(python -c "import json;print(json.load(open('connectors/pg-source.json'))['config']['slot.name'])")
  PREFIX=$(python -c "import json;print(json.load(open('connectors/pg-source.json'))['config']['topic.prefix'])")
  TABLES=$(python -c "import json;print(' '.join(t.strip() for t in json.load(open('connectors/pg-source.json'))['config']['table.include.list'].split(',')))")

  # Record where every topic stands now, so the snapshot can be proven later.
  BEFORE_FILE=$(mktemp)
  for TABLE in $TABLES; do
    echo "$PREFIX.$TABLE $(topic_end "$PREFIX.$TABLE")" >> "$BEFORE_FILE"
  done

  # 1. Deleting the connector stops the task and releases the slot.
  #
  #    It does NOT clear the connector's source offsets: those live in the
  #    compacted cdc_connect_offsets topic and survive the delete. Unless they
  #    are removed the next connector resumes from the stored LSN, skips the
  #    snapshot, and never publishes a table whose snapshot records have
  #    already rolled off its topic.
  curl -s -X DELETE "$CONNECT/connectors/$CONNECTOR_NAME" >/dev/null || true
  sleep 3

  # 2. Drop the replication slot so PostgreSQL forgets the old read position.
  docker exec cdc-postgres psql -U cdcuser -d db_cdc -tAc \
    "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE slot_name='$SLOT_NAME';" >/dev/null 2>&1 || true

  # 3. Tombstone only this connector's offset keys (null value == delete).
  #    Keys are matched by their connector-name element, so any other
  #    connector's offsets sharing the topic are left untouched.
  docker exec -i cdc-sink env \
      KAFKA_BOOTSTRAP=cdc-kafka:9092 \
      CONNECTOR_NAME="$CONNECTOR_NAME" \
      python - <<'PY'
import json, os
from confluent_kafka import Consumer, Producer, TopicPartition

bootstrap = os.environ["KAFKA_BOOTSTRAP"]
name = os.environ["CONNECTOR_NAME"]
topic = "cdc_connect_offsets"

c = Consumer({"bootstrap.servers": bootstrap,
              "group.id": "cdc-offset-reset-%d" % os.getpid(),
              "enable.auto.commit": False,
              "auto.offset.reset": "earliest"})
md = c.list_topics(topic, timeout=10).topics[topic]
c.assign([TopicPartition(topic, p, 0) for p in md.partitions])

# Latest value per (partition, key): Connect reads the offsets topic one
# partition at a time, so a key only counts as cleared once the newest record
# in EVERY partition that holds it is a tombstone.
latest, idle = {}, 0
while idle < 3:
    m = c.poll(1.0)
    if m is None:
        idle += 1
        continue
    idle = 0
    if m.error() or m.key() is None:
        continue
    try:
        parsed = json.loads(m.key())
    except ValueError:
        continue
    # Offset keys are [connectorName, partitionMap]. Match the name only.
    if isinstance(parsed, list) and parsed and parsed[0] == name:
        latest[(m.partition(), bytes(m.key()))] = m.value()
c.close()

# Tombstone the key in each partition that carries it. A tombstone sent to a
# different partition is written to a different log and is never applied.
targets = [(p, k) for (p, k), v in latest.items() if v is not None]
if targets:
    prod = Producer({"bootstrap.servers": bootstrap})
    for part, key in targets:
        prod.produce(topic, key=key, value=None, partition=part)
    prod.flush(10)
print("offset keys cleared: %d" % len(targets))
PY
  # Let the worker's offset-log reader consume the tombstones before the
  # connector is registered again.
  sleep 3
  echo "  connector, replication slot and source offsets cleared"
fi

if curl -fsS "$CONNECT/connectors/$CONNECTOR_NAME" >/dev/null 2>&1; then
  echo "  connector already registered"
  curl -s -X PUT "$CONNECT/connectors/$CONNECTOR_NAME/config" \
    -H 'Content-Type: application/json' \
    --data-binary "$(python -c "import json;print(json.dumps(json.load(open('connectors/pg-source.json'))['config']))")" >/dev/null
  echo "  configuration refreshed"
else
  curl -fsS -X POST "$CONNECT/connectors" \
    -H 'Content-Type: application/json' \
    --data-binary "@connectors/pg-source.json" >/dev/null
  echo "  registered $CONNECTOR_NAME"
fi

echo "  waiting for RUNNING ..."
for i in $(seq 1 60); do
  STATE=$(curl -s "$CONNECT/connectors/$CONNECTOR_NAME/status" | python -c "
import json,sys
d=json.load(sys.stdin)
print(d['connector']['state'], (d['tasks'][0]['state'] if d.get('tasks') else 'NOTASK'))
" 2>/dev/null || echo "PENDING PENDING")
  case "$STATE" in
    "RUNNING RUNNING") echo "  connector RUNNING"; break ;;
    *FAILED*) echo "  connector FAILED: $STATE"; curl -s "$CONNECT/connectors/$CONNECTOR_NAME/status"; exit 1 ;;
  esac
  sleep 2
done

if [ "${1:-}" = "--reset" ]; then
  # A fresh snapshot is the whole point of --reset, so prove it happened:
  # every included table's topic must gain records, not merely be non-empty.
  echo "  waiting for the snapshot to republish every table ..."
  SNAPSHOT_OK=0
  for i in $(seq 1 40); do
    READY=1
    while read -r TOPIC BEFORE; do
      [ "$(topic_end "$TOPIC")" -gt "$BEFORE" ] || READY=0
    done < "$BEFORE_FILE"
    if [ "$READY" -eq 1 ]; then SNAPSHOT_OK=1; break; fi
    sleep 2
  done
  while read -r TOPIC BEFORE; do
    END=$(topic_end "$TOPIC")
    if [ "$END" -gt "$BEFORE" ]; then
      echo "    $TOPIC: $BEFORE -> $END record(s)"
    else
      echo "    $TOPIC: still $END record(s) - snapshot did not republish"
    fi
  done < "$BEFORE_FILE"
  rm -f "$BEFORE_FILE"
  [ "$SNAPSHOT_OK" -eq 1 ] \
    || { echo "  snapshot verification FAILED"; exit 1; }
  echo "  snapshot verified"
fi

echo "=== 6/6 Kibana data view ============================================="
KIBANA="http://localhost:5601"
for i in $(seq 1 30); do
  if curl -fsS "$KIBANA/api/status" >/dev/null 2>&1; then break; fi
  sleep 2
done
if curl -fsS "$KIBANA/api/data_views" -H 'kbn-xsrf: true' \
     | grep -q '"title":"cdc-\*"'; then
  echo "  data view cdc-* already exists"
elif curl -fsS -X POST "$KIBANA/api/data_views/data_view" \
       -H 'kbn-xsrf: true' -H 'Content-Type: application/json' \
       --data-binary '{"data_view":{"title":"cdc-*","name":"CDC Documents","timeFieldName":"createdAt"}}' >/dev/null; then
  echo "  created data view CDC Documents (cdc-*)"
else
  echo "  WARN Kibana not ready, create the data view by hand (see README)"
fi

cat <<'EOF'

=== ready =============================================================
  Kafbat UI      : http://localhost:8080
  Kibana         : http://localhost:5601
  Kafka topics   : docker exec cdc-kafka /opt/kafka/bin/kafka-topics.sh \
                     --bootstrap-server localhost:9092 --list
  Connector      : curl -s localhost:8083/connectors/pg-orders-source/status
  Elasticsearch  : curl -s localhost:9200/_cat/indices/cdc-*?v
  Sink log       : docker logs -f cdc-sink
  Prove sync     : ./verify.sh
EOF
