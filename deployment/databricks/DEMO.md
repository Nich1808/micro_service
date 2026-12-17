# Challenge 7 — LIVE DEMO RUNBOOK (PostgreSQL → Databricks Lakehouse)

Target length: 8–12 minutes. Everything below is already running / pre-built.
Flow 1 run ≈ 20 s. Flow 2 run ≈ **62 s** (jar cache is warmed in the
`databricks_ivy-cache` volume — do not delete that volume before the demo).

---

## 0. Before you press record (30 seconds)

> **Git Bash users — run this first in every new terminal.**
> Without it, `--entrypoint python ... /app/verify_silver.py` becomes
> `C:/Program Files/Git/app/verify_silver.py` and fails with "can't open file".
> ```bash
> export MSYS_NO_PATHCONV=1
> ```

```bash
# stack must show cdc-kafka, cdc-connect, cdc-postgres as healthy
docker ps --format "{{.Names}}\t{{.Status}}"
```

If anything is down:
```bash
cd deployment/cdc && ./setup.sh
cd ../databricks && ./setup.sh
```

Open in browser tabs:
| Tab | URL | What it proves |
| --- | --- | --- |
| Debezium status | http://localhost:8083/connectors/pg-orders-source/status | connector RUNNING |
| Kafbat UI | http://localhost:8080 | topics `cdc.public.*` + messages |
| Kibana (optional, challenge 4) | http://localhost:5601 | previous challenge |

Logos per ISTAD format: ISTAD left (10%), MTPC right (22%), CBRD right (11%).

---

## 1. Architecture (60 s) — say this while pointing at `README.md` diagram

> "PostgreSQL writes to its WAL. Debezium, running as a Kafka Connect source with
> `pgoutput`, reads that WAL and publishes one JSON envelope per row change to
> Kafka topics `cdc.public.customers`, `.orders`, `.order_items`. The envelope has
> `op` = r/c/u/d, and `before` / `after` row images.
>
> The same Kafka stream is consumed by two independent flows:
> Flow 1 — a Python consumer that appends raw events into a Delta **Bronze** table,
> with manual offset commits and an event_id dedup ledger.
> Flow 2 — Spark Structured Streaming using the Kafka source, `checkpointLocation`,
> dedup by `event_id`, writing **Bronze**, then a Delta `MERGE` into **Silver**
> keyed on primary key with an LSN guard."

Show the connector config (this is the graded part):
```bash
cat deployment/cdc/connectors/pg-source.json
```
Call out: `plugin.name=pgoutput`, `slot.name`, `publication.autocreate.mode`,
`table.include.list`, `decimal.handling.mode=string`, `topic.prefix=cdc`.

Show live status:
```bash
curl -s http://localhost:8083/connectors/pg-orders-source/status
```

---

## 2. Show the topics and raw CDC events (60 s)

http://localhost:8080 → Topics → `cdc.public.customers` → Messages.

Or in the terminal:
```bash
docker exec cdc-kafka /opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic cdc.public.customers \
  --from-beginning --max-messages 1
```
Point at `"op":"r"`, `"before":null`, `"after":{...}`, `"source":{"lsn":...}`.

---

## 3. Drive INSERT / UPDATE / DELETE live (3 min)

Flow 1 is fast (~20 s per run). Run Flow 2 **once at the end** — it needs to
download ~250 MB of Delta/Kafka jars the first time (cached afterwards).

```bash
cd deployment/databricks
FLOW1="docker compose -f docker-compose.lakehouse.yaml run --rm -e RUN_SECONDS=20 flow1-bronze"

# Pre-clean: email is UNIQUE, so a leftover row from a previous take makes the
# INSERT fail with a duplicate-key error.
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"DELETE FROM customers WHERE email='demo.live@example.com';"

# INSERT
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"BEGIN; INSERT INTO customers (full_name,email,phone)
 VALUES ('Demo Student','demo.live@example.com','+855 12 999 999') RETURNING id; COMMIT;"
$FLOW1          # expect: BULK ok: 1 new event(s)

# UPDATE
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"UPDATE customers SET status='BLOCKED' WHERE email='demo.live@example.com';"
$FLOW1          # expect: BULK ok: 1 new event(s)

# DELETE
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"DELETE FROM customers WHERE email='demo.live@example.com';"
$FLOW1          # expect: BULK ok: 1 new event(s)
```

Show the three events landed in Bronze (`op` = c, u, d):
```bash
docker compose -f docker-compose.lakehouse.yaml run --rm --entrypoint python flow1-bronze \
  /app/inspect_delta.py
docker compose -f docker-compose.lakehouse.yaml run --rm --entrypoint python flow1-bronze \
  /app/verify_silver.py --bronze-latest-op customers <INSERTED_ID> d
```

### Flow 1 dedup proof (optional, 20 s)

The dedup group persists across `setup.sh --reset` (that only deletes
`lakehouse-bronze-flow1`), so **before a second take** delete it, otherwise the
replay polls nothing and prints no "already in the ledger" line:

```bash
export MSYS_NO_PATHCONV=1
docker exec cdc-kafka /opt/kafka/bin/kafka-consumer-groups.sh \
  --bootstrap-server localhost:9092 --delete --group lakehouse-dedup-demo
```

Then:
```bash
docker compose -f docker-compose.lakehouse.yaml run --rm -e RUN_SECONDS=20 \
  -e KAFKA_GROUP=lakehouse-dedup-demo flow1-bronze 2>&1 | grep -E "ledger|BULK"
```
Expect (verified):
```
batch of 41 already in the ledger, nothing to write
BULK ok: 0 new event(s) -> bronze/cdc_events
```

### Flow 2 — Spark merges Bronze into Silver (one run, ~60 s warm)

```bash
docker compose -f docker-compose.lakehouse.yaml run --rm flow2-spark 2>&1 \
  | grep -E "^bronze:|^silver_|ERROR"
```
Expect `silver_customers: 5 row(s)` — the demo row is gone because the last
event for that key was `d`.

Talking points while it runs:
- The **container** runs `flow2_stream.py --mode both` as a batch pass (Bronze, then Silver).
  `availableNow` is the **notebook** trigger — don't mix the two up when narrating.
- `checkpointLocation` = exactly-once *source* progress; `dropDuplicates("event_id")` = dedup.
- Silver `MERGE ... WHEN MATched UPDATE` keyed on `id`, guarded by `s._lsn >= t._lsn`.
- Deletes run **after** upserts inside a micro-batch, so `INSERT` then `DELETE` in
  the same batch ends deleted.
- UPDATE never adds a row; DELETE removes it.

Final assertions:
```bash
docker compose -f docker-compose.lakehouse.yaml run --rm --entrypoint python flow1-bronze \
  /app/verify_silver.py --absent customers demo.live@example.com
docker compose -f docker-compose.lakehouse.yaml run --rm --entrypoint python flow1-bronze \
  /app/verify_silver.py --count customers 5
```

---

## 6. Databricks notebooks (90 s)

Open `deployment/databricks/notebooks/` and show each file:

| File | Say |
| --- | --- |
| `01_flow1_python_consumer_bronze.py` | `kafka-python` consumer, `enable_auto_commit=False`, Delta MERGE dedup, writes Bronze |
| `02_flow2_bronze_kafka_stream.py` | `spark.readStream.format("kafka")`, checkpoint, `dropDuplicates("event_id")` → Bronze |
| `03_flow2_silver_merge.py` | Bronze → Silver MERGE, `_lsn` guard, deletes after upserts |
| `04_validate_lakehouse.py` | asserts Bronze == Silver == PostgreSQL, duplicates = 0 |

Honesty line if asked about the cloud:
> "Databricks Community Edition is cloud-only and cannot resolve this machine's
> Docker network, so I run the identical logic in containers here; the notebooks
> are the deliverables and take `kafka_bootstrap` as a widget."

---

## 7. Full proof (optional, ~4 min) — the money shot

```bash
cd deployment/databricks && ./verify.sh
```
Ends with:
```
PASS silver_customers contains email=...
PASS silver_customers.status = BLOCKED
PASS silver_customers no longer contains email=...
PASS silver_customers matches PostgreSQL (5 rows)
ALL CHECKS PASSED - PostgreSQL, Bronze and Silver are in sync.
11 assertion(s) passed
```

---

## Fast path — if you only have 3 minutes

Skip the architecture monologue; show results, then one live change.

```bash
export MSYS_NO_PATHCONV=1      # Git Bash only; required for /app/... paths
cd deployment/databricks
# 1. prove it before you talk
./verify.sh | tail -5          # ends: ALL CHECKS PASSED, 11 assertions

# 2. one live INSERT through the whole chain
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"INSERT INTO customers (full_name,email,phone)
 VALUES ('Quick Demo','quick.demo@example.com','+855 12 888 888') RETURNING id;"
docker compose -f docker-compose.lakehouse.yaml run --rm -e RUN_SECONDS=20 flow1-bronze
docker compose -f docker-compose.lakehouse.yaml run --rm flow2-spark
docker compose -f docker-compose.lakehouse.yaml run --rm --entrypoint python flow1-bronze \
  /app/verify_silver.py --present customers quick.demo@example.com

# 3. clean up so the state matches your slides
docker exec cdc-postgres psql -U cdcuser -d db_cdc -c \
"DELETE FROM customers WHERE email='quick.demo@example.com';"
```

---

## If something breaks

| Symptom | Fix |
| --- | --- |
| Spark killed, exit 137 | `docker stop cdc-kibana cdc-kafka-ui` (free ~700 MB), retry |
| Flow 1 reads 0 events | topic not created yet → wait, or re-run `deployment/cdc/setup.sh` |
| Connector not RUNNING | `curl -X POST localhost:8083/connectors -H 'Content-Type: application/json' -d @deployment/cdc/connectors/pg-source.json` |
| Port 8083 not answering for 30 s | connector still restarting, wait |
| Silver has stale row | re-run Flow 2; its checkpoint is `_checkpoints` in the volume |
