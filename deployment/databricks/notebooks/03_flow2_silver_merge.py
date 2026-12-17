# Databricks notebook source
# MAGIC %md
# MAGIC # Flow 2 (b) — Bronze → **Silver** with MERGE (upsert + delete)
# MAGIC
# MAGIC The Silver layer holds the **current state** of every source table: one row per
# MAGIC primary key, exactly like the PostgreSQL table, but as Delta.
# MAGIC
# MAGIC Bronze is an append-only event log; Silver is the materialised result of applying
# MAGIC those events in order. Applying them is a Delta `MERGE`:
# MAGIC
# MAGIC | CDC `op` | Silver action |
# MAGIC | --- | --- |
# MAGIC | `c` / `r` | insert if the key is new |
# MAGIC | `u` | overwrite the row |
# MAGIC | `d` | delete the row |
# MAGIC
# MAGIC Two correctness details that are easy to get wrong:
# MAGIC
# MAGIC 1. **Ordering.** Events are applied in **LSN order**, and a merge only wins when
# MAGIC    `s._lsn >= t._lsn`. A late or replayed event with an older LSN is therefore
# MAGIC    ignored instead of corrupting the row — this is the deduplication guarantee.
# MAGIC 2. **Deletes after upserts.** Within one micro-batch an `INSERT` and its `DELETE`
# MAGIC    can both appear. Deleting last, with the same LSN guard, resolves them
# MAGIC    chronologically.

# COMMAND ----------

dbutils.widgets.text("base_path", "/tmp/cdc_lakehouse/flow2", "Base path (DBFS)")
dbutils.widgets.text("database", "cdc_flow2", "Database")
dbutils.widgets.dropdown("trigger", "availableNow", ["availableNow", "processingTime"], "Trigger")

BASE_PATH = dbutils.widgets.get("base_path").rstrip("/")
DATABASE = dbutils.widgets.get("database")
TRIGGER = dbutils.widgets.get("trigger")

BRONZE_TABLE = f"{DATABASE}.bronze_cdc_events"
CHECKPOINT = f"{BASE_PATH}/_checkpoints/silver"

from pyspark.sql import Window
from pyspark.sql import functions as F
from delta.tables import DeltaTable

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Per-table type mapping
# MAGIC
# MAGIC The relational types are declared explicitly, which is the schema-mapping step the
# MAGIC assignment asks for:
# MAGIC
# MAGIC * `NUMERIC(12,2)` arrives as a **string** (`decimal.handling.mode=string` in the
# MAGIC   connector) → cast to `DECIMAL(12,2)`.
# MAGIC * `TIMESTAMPTZ` arrives as an ISO-8601 string → cast to `TIMESTAMP`.
# MAGIC * `UUID` stays `STRING` (Delta has no UUID type).
# MAGIC * `INTEGER` stays `INT`.

# COMMAND ----------

TABLES: dict[str, tuple[str, dict[str, str]]] = {
    "customers": (
        "id STRING, full_name STRING, email STRING, phone STRING, "
        "status STRING, created_at STRING, updated_at STRING",
        {"created_at": "TIMESTAMP", "updated_at": "TIMESTAMP"},
    ),
    "orders": (
        "id STRING, customer_id STRING, order_number STRING, status STRING, "
        "total_amount STRING, currency STRING, created_at STRING, updated_at STRING",
        {"total_amount": "DECIMAL(12,2)", "created_at": "TIMESTAMP", "updated_at": "TIMESTAMP"},
    ),
    "order_items": (
        "id STRING, order_id STRING, product_name STRING, quantity INT, "
        "unit_price STRING, created_at STRING",
        {"unit_price": "DECIMAL(12,2)", "created_at": "TIMESTAMP"},
    ),
}

for table, (ddl, _casts) in TABLES.items():
    spark.sql(f"""
        CREATE TABLE IF NOT EXISTS {DATABASE}.silver_{table} (
            {ddl},
            _lsn       BIGINT,
            _op        STRING,
            _applied_ts TIMESTAMP
        ) USING DELTA
    """)
    print("ready:", f"{DATABASE}.silver_{table}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Batch transformer
# MAGIC
# MAGIC `foreachBatch` gives us the micro-batch as a DataFrame, which is what a `MERGE`
# MAGIC needs — that is why the Silver write is not a plain `append`.

# COMMAND ----------

def latest_per_key(events):
    """Keep only the newest CDC event per primary key inside this micro-batch."""
    w = Window.partitionBy("pk").orderBy(F.col("lsn").desc_nulls_last())
    return (events
            .withColumn("rn", F.row_number().over(w))
            .where("rn = 1")
            .drop("rn"))


def typed_rows(events, ddl: str, casts: dict[str, str]):
    """Extract before/after JSON, apply it to the declared DDL, cast the columns."""
    json_col = F.when(F.col("op") == "d",
                      F.get_json_object("payload", "$.before")) \
                .otherwise(F.get_json_object("payload", "$.after"))
    parsed = (events
              .withColumn("row_json", json_col)
              .select("op", "lsn", F.from_json("row_json", ddl).alias("r"))
              .select("op", "lsn", "r.*"))
    for column, target_type in casts.items():
        parsed = parsed.withColumn(column, F.col(column).cast(target_type))
    return parsed.where(F.col("id").isNotNull())


def apply_batch(batch_df, batch_id: int) -> None:
    batch_df.persist()
    try:
        for table, (ddl, casts) in TABLES.items():
            events = batch_df.where(F.col("table_name") == table)
            if events.limit(1).count() == 0:
                continue
            events = latest_per_key(events)
            target = DeltaTable.forName(spark, f"{DATABASE}.silver_{table}")

            # ---- upserts (c / r / u) -------------------------------------
            upserts = (typed_rows(events.where(F.col("op").isin("r", "c", "u")), ddl, casts)
                       .withColumn("_lsn", F.col("lsn"))
                       .withColumn("_op", F.col("op"))
                       .withColumn("_applied_ts", F.current_timestamp()))
            if upserts.limit(1).count() > 0:
                (target.alias("t")
                 .merge(upserts.alias("s"), "t.id = s.id")
                 .whenMatchedUpdateAll(condition="s._lsn >= t._lsn")   # late event loses
                 .whenNotMatchedInsertAll()
                 .execute())

            # ---- deletes (d) — applied after upserts ---------------------
            deletes = (typed_rows(events.where(F.col("op") == "d"), ddl, casts)
                       .select(F.col("id"), F.col("lsn").alias("_lsn")))
            if deletes.limit(1).count() > 0:
                (target.alias("t")
                 .merge(deletes.alias("s"), "t.id = s.id")
                 .whenMatchedDelete(condition="s._lsn >= t._lsn")
                 .execute())

            print(f"batch {batch_id}: silver_{table} upserted "
                  f"{upserts.count()} / deleted {deletes.count()}")
    finally:
        batch_df.unpersist()

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. Stream Bronze → Silver
# MAGIC
# MAGIC Bronze is read with `readStream` (not `read`): the pipeline stays incremental when
# MAGIC new events land. `checkpointLocation` is separate from the Bronze checkpoint so each
# MAGIC stage tracks its own progress.

# COMMAND ----------

bronze = (spark.readStream
          .format("delta")
          .option("ignoreDeletes", "false")
          .table(BRONZE_TABLE))

writer = (bronze.writeStream
          .foreachBatch(apply_batch)
          .option("checkpointLocation", CHECKPOINT)
          .outputMode("append")
          .queryName("silver_upsert"))

writer = (writer.trigger(availableNow=True) if TRIGGER == "availableNow"
          else writer.trigger(processingTime="10 seconds"))

query = writer.start()
query.awaitTermination()

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Silver is the current state of PostgreSQL
# MAGIC
# MAGIC Compare the counters with `SELECT count(*)` on the source tables: they must match.

# COMMAND ----------

counts = {table: spark.table(f"{DATABASE}.silver_{table}").count() for table in TABLES}
for table, rows in counts.items():
    print(f"silver_{table:<12} {rows:>5} row(s)")

# COMMAND ----------

# MAGIC %md
# MAGIC ### No duplicate primary keys
# MAGIC A correct Silver layer has exactly one row per source key — the result of the MERGE,
# MAGIC not of luck.

# COMMAND ----------

for table in TABLES:
    total = spark.table(f"{DATABASE}.silver_{table}").count()
    distinct = spark.table(f"{DATABASE}.silver_{table}").select("id").distinct().count()
    print(f"silver_{table:<12} rows={total:<5} distinct ids={distinct:<5} duplicates={total - distinct}")
    assert total == distinct, f"duplicate keys in silver_{table}"

# COMMAND ----------

display(spark.sql(f"SELECT * FROM {DATABASE}.silver_customers ORDER BY _applied_ts DESC"))
display(spark.sql(f"SELECT * FROM {DATABASE}.silver_orders ORDER BY _applied_ts DESC"))



