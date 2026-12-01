# PostgreSQL → Databricks Community Data Lakehouse (Change Data Capture)

Challenge 7 (20 pts). The Debezium connector from
[`../cdc`](../cdc) keeps publishing every row change to Kafka. This directory
turns that stream into a **Bronze / Silver medallion lakehouse** in two
independent flows, exactly as the assignment specifies.

```
                       ┌─────────────────────────── Flow 1 ───────────────────────────┐
                       │  Python Kafka consumer (kafka-python)                        │
                       │    subscribe → transform → append                            │
                       │    manual offset commit + dedup ledger                        │
PostgreSQL ──WAL──▶ Debezium ──▶ Kafka ──┤                                                     ├──▶ Bronze (Delta)
 wal_level=logical  connector   cdc.public.{customers,orders,order_items}                     │      raw event log
                                                                                            │
                       │  ┌─────────────────────────── Flow 2 ───────────────────────────┐
                       └──▶ Spark Structured Streaming (`format("kafka")`)              │
                              checkpoint → Bronze (Delta, deduplicated by event_id)      │
                                     → Silver (Delta, MERGE per primary key, LSN ordered)│
                                                                                          ▼
                                                                              Bronze + Silver tables
```

| Flow | Requirement | Implementation |
| --- | --- | --- |
| **1** | Python Kafka consumer | `notebooks/01_flow1_python_consumer_bronze.py`, `flow1/bronze_consumer.py` |
| | Subscribe to CDC topics | all three `cdc.public.*` topics |
| | Extract + transform events | Debezium envelope → flat Bronze row (`op`, `table_name`, `pk`, `lsn`) |
| | INSERT / UPDATE / DELETE | `op` in `r,c,u,d` is preserved; `d` reads the `before` image |
| | Ingest raw into Bronze | append-only Delta, full `payload` kept verbatim |
| | Offset management | `enable.auto.commit=False`, commit **after** the Delta write |
| | Duplicate handling | `event_id = topic-partition-offset` ledger / Delta `MERGE` |
| **2** | Kafka as a data source | `spark.readStream.format("kafka")` |
| | Spark Structured Streaming | `notebooks/02_flow2_bronze_kafka_stream.py` |
| | Extract + transform | `get_json_object` lifts metadata, payload stays raw |
| | INSERT / UPDATE / DELETE | Silver `MERGE`: upsert for `r,c,u`, delete for `d` |
| | Checkpointing + dedup | `checkpointLocation` per stage, `dropDuplicates("event_id")`, `_lsn` guard |
| | Bronze and Silver | `notebooks/03_flow2_silver_merge.py` |

---

## Layout

| Path | Purpose |
| --- | --- |
| `notebooks/01_flow1_python_consumer_bronze.py` | **Flow 1** — Databricks notebook |
| `notebooks/02_flow2_bronze_kafka_stream.py` | **Flow 2a** — Kafka → Bronze streaming |
| `notebooks/03_flow2_silver_merge.py` | **Flow 2b** — Bronze → Silver MERGE |
| `notebooks/04_validate_lakehouse.py` | validation for either flow |
| `flow1/bronze_consumer.py` | containerised Flow 1 (proves the pipeline locally) |
| `flow2/flow2_stream.py` | containerised Flow 2 (Spark, local) |
| `docker-compose.lakehouse.yaml` | add-on stack, joins the existing `ite-net` |
| `setup.sh` / `verify.sh` | reproducible start and proof |

The notebooks are the deliverable; the containers exist because **Databricks
Community Edition runs in the cloud and cannot reach this Docker network**, so
the same logic has to be provable locally before it is pasted into Databricks.

---

## Medallion layers

### Bronze — raw, append-only

| Column | Type | Source |
| --- | --- | --- |
| `event_id` | STRING | `topic-partition-offset`, the dedup key |
| `op` | STRING | `r` snapshot, `c` insert, `u` update, `d` delete |
| `table_name` | STRING | `source.table` |
| `pk` | STRING | `after.id`, or `before.id` for a delete |
| `lsn` | BIGINT | `source.lsn` — PostgreSQL log sequence number |
| `event_ts_ms` | BIGINT | `ts_ms` — when the change happened |
| `ingest_ts` | TIMESTAMP | when the lakehouse received it |
| `kafka_topic` / `kafka_partition` / `kafka_offset` | STRING / INT / BIGINT | Kafka coordinates |
| `payload` | STRING | the untouched Debezium envelope |

Nothing is typed or dropped at this layer. That is deliberate: three source
tables have three different shapes, and a raw layer that rejects unknown columns
silently loses data.

### Silver — current state

One Delta table per source table, one row per primary key, plus `_lsn`, `_op`
and `_applied_ts` for lineage.

Type mapping applied on the way in:

| PostgreSQL | Debezium JSON | Silver |
| --- | --- | --- |
| `UUID` | string | `STRING` |
| `VARCHAR` | string | `STRING` |
| `INTEGER` | number | `INT` |
| `NUMERIC(12,2)` | **string** (`decimal.handling.mode=string`) | `DECIMAL(12,2)` |
| `TIMESTAMPTZ` | ISO-8601 string | `TIMESTAMP` |

---

## Why the MERGE looks the way it does

```python
target.merge(upserts, "t.id = s.id")
      .whenMatchedUpdateAll(condition="s._lsn >= t._lsn")
      .whenNotMatchedInsertAll()
```

* **`s._lsn >= t._lsn`** — an event only wins if it is not older than what the
  target already holds. A replayed or out-of-order event is ignored, so the
  pipeline is **idempotent** even though Kafka delivery is at-least-once.
* **Deletes run after upserts, with the same guard.** Inside one micro-batch an
  `INSERT` and its `DELETE` can both appear; deleting second makes the
  chronologically later operation win.
* **`latest_per_key`** reduces a micro-batch to one event per key before merging,
  so the intermediate `INSERT`/`UPDATE` churn never needs to hit the table.

---

## Run it locally (verified path)

The CDC stack must be running first.

```bash
cd deployment/cdc && ./setup.sh          # PostgreSQL + Kafka + Debezium + sink
cd ../databricks
./setup.sh                               # Flow 1 then Flow 2
./verify.sh                              # INSERT/UPDATE/DELETE assertions
```

`./setup.sh --reset` wipes the lakehouse volume and the consumer group so the
next run replays the whole topic from the beginning.

Expected output of `verify.sh`:

```
PASS silver_customers contains email=lakehouse.demo@example.com
PASS silver_customers.status = BLOCKED
PASS silver_customers no longer contains email=lakehouse.demo@example.com
PASS silver_customers matches PostgreSQL (3 rows)
ALL CHECKS PASSED - PostgreSQL, Bronze and Silver are in sync.
```

> **RAM.** This Docker VM has 5.6 GB. Spark (Flow 2) needs ~1.2 GB on top of the
> CDC stack. If it is killed with exit code 137, stop `cdc-kibana` and
> `cdc-kafka-ui` first (`docker stop cdc-kibana cdc-kafka-ui`) — they are only
> viewers and can be restarted.

---

## Run it on Databricks Community Edition

### 1. Workspace and cluster

1. https://community.cloud.databricks.com → sign up (free) → **Create a cluster**.
2. Runtime **13.3 LTS** or **14.3 LTS**, *single node*. Community Edition gives
   exactly one cluster; that is enough.
3. **Libraries → Install new → Maven → Coordinates**:
   ```
   org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.0
   ```
   Install, then **Restart cluster**. This provides the `kafka` data source —
   without it `format("kafka")` fails with `ClassNotFoundException`.

### 2. Import the notebooks

**Workspace → Import** each file from `notebooks/` (they already carry the
`# Databricks notebook source` header, so Databricks recognises them).

Run them in order: `01` (or `02` → `03`), then `04` to validate.

### 3. Point the notebook at Kafka

Every notebook takes widgets; the only value that changes is
`kafka_bootstrap`. The Docker broker advertises `cdc-kafka:9092`, which is a
private container name — Databricks cannot resolve it. Choose one of:

**Option A — free cloud Kafka (recommended, most reliable).**
Create a cluster on Confluent Cloud / Redpanda Cloud / Upstash, then point the
Debezium connector's **producer** at it. A source connector publishes through
the worker producer, so the override goes in the connector config
(`connectors/pg-source.json` in `../cdc`):

```json
"producer.override.bootstrap.servers": "<cluster>.confluent.cloud:9092",
"producer.override.security.protocol": "SASL_SSL",
"producer.override.sasl.mechanism": "PLAIN",
"producer.override.sasl.jaas.config": "org.apache.kafka.common.security.plain.PlainLoginModule required username='<key>' password='<secret>';"
```

Then in the notebook set `kafka_bootstrap` to the same host and add the SASL
options to `readStream`:

```python
.option("kafka.security.protocol", "SASL_SSL")
.option("kafka.sasl.mechanism", "PLAIN")
.option("kafka.sasl.jaas.config", "...")
```

**Option B — tunnel the local broker.** Run `ngrok tcp 19092`, then set the
broker's advertised listener to the tunnel's `host:port` (it must match what the
client sees, otherwise the broker hands back an unreachable address). Fragile;
use only if Option A is not possible.

**Option C — local lakehouse only.** If neither is available, run
`./setup.sh` + `./verify.sh` here to prove the pipeline and show the Databricks
notebooks as the implementation. Do not claim a live Databricks run.

### 4. Widget defaults on Databricks

| Widget | Value |
| --- | --- |
| `kafka_bootstrap` | your reachable broker |
| `topics` | `cdc.public.customers,cdc.public.orders,cdc.public.order_items` |
| `base_path` | `/tmp/cdc_lakehouse/flow2` (Flow 1: `.../flow1`) |
| `database` | `cdc_flow2` (Flow 1: `cdc_flow1`) |
| `trigger` | `availableNow` — drains the backlog then stops, ideal for a demo |

`availableNow` is the reason the notebooks behave like a batch job: the stream
processes everything currently available and terminates, so the marker sees a
finished result instead of a progress bar.

### 5. Drive changes

Run the SQL in IntelliJ IDEA / DBeaver / `psql` against `localhost:9545`
(`db_cdc` / `cdcuser` / `cdcpass`), then re-run the notebook:

```sql
INSERT INTO customers (full_name, email, phone)
VALUES ('Lakehouse Demo', 'lakehouse.demo@example.com', '+855 12 777 777')
RETURNING id, full_name, status;

UPDATE customers SET status = 'BLOCKED' WHERE email = 'lakehouse.demo@example.com';

DELETE FROM customers WHERE email = 'lakehouse.demo@example.com';
```

---

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `ClassNotFoundException: kafka.DefaultSource` | Kafka connector not installed | install the Maven library, restart the cluster |
| `kafka.vendor.six.moves` ImportError | `kafka-python` 2.0.2 on Python 3.12 | pin `kafka-python==2.1.5`, or use `confluent-kafka` (what the container does) |
| Notebook reads 0 events | `startingOffsets=latest` and no new change yet | run an `INSERT`, or use `earliest` |
| Bronze grows, Silver empty | Silver notebook not run | run `03`, its checkpoint is separate |
| Spark container exit code 137 | out of memory | `docker stop cdc-kibana cdc-kafka-ui`, or `--driver-memory 700m` |
| Duplicate rows in Silver | MERGE predicate lost the `_lsn` guard | restore `s._lsn >= t._lsn` |
