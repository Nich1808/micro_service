# Databricks notebook source
# MAGIC %md
# MAGIC # Flow 1 — Python Kafka consumer → Databricks **Bronze**
# MAGIC
# MAGIC Challenge 7 (20 pts): PostgreSQL → Databricks Community Data Lakehouse.
# MAGIC
# MAGIC This notebook is a **Python Kafka consumer** (`kafka-python`) that subscribes to the
# MAGIC Debezium CDC topics, extracts the envelope, handles `INSERT` / `UPDATE` / `DELETE`,
# MAGIC and appends the **raw** events to a Delta **Bronze** table.
# MAGIC
# MAGIC Bronze is append-only and lossless: we keep the full Debezium `payload` as a string
# MAGIC and lift only the metadata needed for the Silver layer (op, table, lsn, primary key).
# MAGIC
# MAGIC Two guarantees are implemented here:
# MAGIC
# MAGIC | Requirement | How |
# MAGIC | --- | --- |
# MAGIC | **Offset management** | `enable.auto.commit=False`; offsets are committed **only after** the Delta MERGE succeeds |
# MAGIC | **Duplicate handling** | `event_id = topic-partition-offset`; a Delta `MERGE ... WHEN NOT MATCHED` makes replays idempotent |
# MAGIC
# MAGIC > At-least-once delivery + idempotent merge = effectively-once into Bronze.

# COMMAND ----------

# MAGIC %pip install kafka-python==2.1.5 --quiet

# COMMAND ----------

# MAGIC %restart_python

# COMMAND ----------

# MAGIC %md
# MAGIC ## 0. Parameters
# MAGIC
# MAGIC `kafka_bootstrap` is the only value that changes between environments. For Databricks
# MAGIC Community Edition the broker must be **publicly reachable** (a cloud broker, or a
# MAGIC tunnel in front of the local Docker Kafka) — see `README.md` §"Connecting Databricks
# MAGIC to Kafka".

# COMMAND ----------

dbutils.widgets.text("kafka_bootstrap", "cdc-kafka:9092", "Kafka bootstrap servers")
dbutils.widgets.text("topics", "cdc.public.customers,cdc.public.orders,cdc.public.order_items", "Topics")
dbutils.widgets.text("base_path", "/tmp/cdc_lakehouse/flow1", "Base path (DBFS)")
dbutils.widgets.text("database", "cdc_flow1", "Database")
dbutils.widgets.text("group_id", "databricks-bronze-flow1", "Consumer group id")
dbutils.widgets.text("max_seconds", "120", "How long to consume (0 = forever)")

KAFKA_BOOTSTRAP = dbutils.widgets.get("kafka_bootstrap")
TOPICS = [t.strip() for t in dbutils.widgets.get("topics").split(",") if t.strip()]
BASE_PATH = dbutils.widgets.get("base_path").rstrip("/")
DATABASE = dbutils.widgets.get("database")
GROUP_ID = dbutils.widgets.get("group_id")
MAX_SECONDS = int(dbutils.widgets.get("max_seconds"))

BRONZE_TABLE = f"{DATABASE}.bronze_cdc_events"
print(f"broker={KAFKA_BOOTSTRAP}\ntopics={TOPICS}\nbronze={BRONZE_TABLE}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Bronze table
# MAGIC
# MAGIC One table for the whole stream (not one per source table) — that is the point of a
# MAGIC raw layer. `table_name` and `pk` are lifted into columns so Silver can filter cheaply.

# COMMAND ----------

spark.sql(f"CREATE DATABASE IF NOT EXISTS {DATABASE} LOCATION '{BASE_PATH}/warehouse/{DATABASE}'")
spark.sql(f"DROP TABLE IF EXISTS {BRONZE_TABLE}")

spark.sql(f"""
CREATE TABLE {BRONZE_TABLE} (
    event_id        STRING  NOT NULL,   -- topic-partition-offset  (dedup key)
    op              STRING,             -- r | c | u | d | t
    table_name      STRING,
    pk              STRING,             -- primary key of the changed row
    lsn             BIGINT,             -- PostgreSQL log sequence number
    event_ts_ms     BIGINT,             -- when the change happened in PostgreSQL
    ingest_ts       TIMESTAMP,          -- when Bronze received it
    kafka_topic     STRING,
    kafka_partition INT,
    kafka_offset    BIGINT,
    payload         STRING              -- untouched Debezium envelope
) USING DELTA
PARTITIONED BY (table_name)
""")
print("created", BRONZE_TABLE)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Envelope handling
# MAGIC
# MAGIC Debezium (JsonConverter, `schemas.enable=false`) emits:
# MAGIC
# MAGIC ```json
# MAGIC {"before": {...}|null, "after": {...}|null, "source": {...}, "op": "c", "ts_ms": 1699}
# MAGIC ```
# MAGIC
# MAGIC | `op` | Meaning | Row used for the primary key |
# MAGIC | --- | --- | --- |
# MAGIC | `r` | Snapshot read (initial copy) | `after` |
# MAGIC | `c` | INSERT | `after` |
# MAGIC | `u` | UPDATE | `after` |
# MAGIC | `d` | DELETE | `before` |
# MAGIC | `t` | TRUNCATE | none — skipped |

# COMMAND ----------

import json
import time
from datetime import datetime, timezone

from pyspark.sql import functions as F
from pyspark.sql.types import (BooleanType, LongType, StringType, StructField,
                               StructType, TimestampType)

BRONZE_SCHEMA = StructType([
    StructField("event_id", StringType(), False),
    StructField("op", StringType(), True),
    StructField("table_name", StringType(), True),
    StructField("pk", StringType(), True),
    StructField("lsn", LongType(), True),
    StructField("event_ts_ms", LongType(), True),
    StructField("ingest_ts", TimestampType(), True),
    StructField("kafka_topic", StringType(), True),
    StructField("kafka_partition", LongType(), True),
    StructField("kafka_offset", LongType(), True),
    StructField("payload", StringType(), True),
])


def to_bronze_row(topic: str, partition: int, offset: int, raw: bytes) -> dict | None:
    """Debezium envelope -> one Bronze row. Returns None for tombstones/truncates."""
    if raw is None:
        return None                      # tombstone emitted by tombstones.on.delete
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        return None

    op = env.get("op")
    if op in (None, "t"):
        return None                      # truncate has no row payload

    source = env.get("source") or {}
    # UPDATE / DELETE carry the previous image in `before`; c/r carry `after`.
    row = env.get("before") if op == "d" else env.get("after")
    pk = row.get("id") if isinstance(row, dict) else None

    return {
        "event_id": f"{topic}-{partition}-{offset}",
        "op": op,
        "table_name": source.get("table") or topic.rsplit(".", 1)[-1],
        "pk": str(pk) if pk is not None else None,
        "lsn": int(source["lsn"]) if source.get("lsn") is not None else None,
        "event_ts_ms": int(env["ts_ms"]) if env.get("ts_ms") is not None else None,
        "ingest_ts": datetime.now(timezone.utc).replace(tzinfo=None),
        "kafka_topic": topic,
        "kafka_partition": partition,
        "kafka_offset": offset,
        "payload": raw.decode("utf-8", errors="replace"),
    }

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. Idempotent Bronze write
# MAGIC
# MAGIC `MERGE ... WHEN NOT MATCHED` is what makes a Kafka **replay** harmless: the same
# MAGIC `event_id` is inserted at most once, so a consumer restart that re-reads offsets
# MAGIC cannot duplicate rows.

# COMMAND ----------

from delta.tables import DeltaTable


def append_to_bronze(rows: list[dict]) -> int:
    """Merge a batch into Bronze, deduplicated by event_id. Returns rows inserted."""
    if not rows:
        return 0
    # In-batch duplicates first: one micro-batch may contain the same event twice.
    unique = {r["event_id"]: r for r in rows}
    src = spark.createDataFrame(list(unique.values()), BRONZE_SCHEMA)

    (DeltaTable.forName(spark, BRONZE_TABLE).alias("t")
        .merge(src.alias("s"), "t.event_id = s.event_id")
        .whenNotMatchedInsertAll()
        .execute())

    return unique.__len__()

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. The consumer loop
# MAGIC
# MAGIC Note the ordering: `append_to_bronze(...)` **then** `consumer.commit(...)`. If the
# MAGIC Delta write raises, offsets stay uncommitted and the events are re-delivered — the
# MAGIC Bronze MERGE makes that retry a no-op instead of a duplicate.

# COMMAND ----------

from kafka import KafkaConsumer, TopicPartition

consumer = KafkaConsumer(
    bootstrap_servers=KAFKA_BOOTSTRAP.split(","),
    group_id=GROUP_ID,
    auto_offset_reset="earliest",
    enable_auto_commit=False,            # we commit manually, after the Delta write
    consumer_timeout_ms=1500,            # makes poll() return so the loop can stop cleanly
    value_deserializer=None,
)
consumer.subscribe(TOPICS)

started = time.time()
total_rows = 0
batch: list[dict] = []

try:
    while MAX_SECONDS == 0 or (time.time() - started) < MAX_SECONDS:
        records = consumer.poll(timeout_ms=1500, max_records=500)
        for tp, messages in records.items():
            for msg in messages:
                row = to_bronze_row(tp.topic, tp.partition, msg.offset, msg.value)
                if row is not None:
                    batch.append(row)

        if batch:
            inserted = append_to_bronze(batch)
            consumer.commit()            # only now is the batch durable
            total_rows += inserted
            print(f"batch: {inserted:4d} rows -> {BRONZE_TABLE} "
                  f"(running total {total_rows}, {len(batch)} consumed)")
            batch.clear()
finally:
    if batch:                            # last batch before stopping
        total_rows += append_to_bronze(batch)
        consumer.commit()
    consumer.close()

print(f"done: {total_rows} rows merged into {BRONZE_TABLE}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 5. Inspect Bronze
# MAGIC
# MAGIC `payload` is kept verbatim; the lifted columns are what Silver will use.

# COMMAND ----------

display(spark.sql(f"""
    SELECT op, table_name, COUNT(*) AS events,
           COUNT(DISTINCT pk) AS distinct_rows,
           MIN(event_ts_ms) AS first_event, MAX(event_ts_ms) AS last_event
    FROM {BRONZE_TABLE}
    GROUP BY op, table_name
    ORDER BY table_name, op
"""))

# COMMAND ----------

display(spark.sql(f"""
    SELECT op, table_name, pk, lsn, kafka_offset, payload
    FROM {BRONZE_TABLE}
    WHERE op = 'c'
    ORDER BY lsn
    LIMIT 5
"""))

# COMMAND ----------

# MAGIC %md
# MAGIC ### Proof that the dedup key works
# MAGIC Every `event_id` must be unique — a replay would have violated this.

# COMMAND ----------

total = spark.table(BRONZE_TABLE).count()
distinct = spark.table(BRONZE_TABLE).select("event_id").distinct().count()
print(f"rows={total}  distinct event_id={distinct}  duplicates={total - distinct}")
assert total == distinct, "duplicate Bronze rows detected"
