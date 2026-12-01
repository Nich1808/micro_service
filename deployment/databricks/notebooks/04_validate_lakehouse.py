# Databricks notebook source
# MAGIC %md
# MAGIC # 4 — Validate the Lakehouse (Bronze + Silver)
# MAGIC
# MAGIC Run this after a demo `INSERT` / `UPDATE` / `DELETE` to prove the three requirements
# MAGIC that the marker is looking for:
# MAGIC
# MAGIC 1. **Every change is captured** — Bronze event count per `op`.
# MAGIC 2. **The lakehouse matches the source** — Silver row count vs PostgreSQL row count.
# MAGIC 3. **Idempotency** — no duplicate `event_id` in Bronze, no duplicate `id` in Silver.

# COMMAND ----------

dbutils.widgets.text("database", "cdc_flow2", "Database (cdc_flow1 or cdc_flow2)")
DATABASE = dbutils.widgets.get("database")

BRONZE = f"{DATABASE}.bronze_cdc_events"
SILVER_TABLES = ["customers", "orders", "order_items"]

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Bronze — the full change history

# COMMAND ----------

display(spark.sql(f"""
    SELECT table_name,
           COUNT(*)                                AS total_events,
           SUM(CASE WHEN op = 'r' THEN 1 ELSE 0 END) AS snapshot_reads,
           SUM(CASE WHEN op = 'c' THEN 1 ELSE 0 END) AS inserts,
           SUM(CASE WHEN op = 'u' THEN 1 ELSE 0 END) AS updates,
           SUM(CASE WHEN op = 'd' THEN 1 ELSE 0 END) AS deletes,
           MAX(lsn)                                AS max_lsn
    FROM {BRONZE}
    GROUP BY table_name
    ORDER BY table_name
"""))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Silver — current state per table

# COMMAND ----------

counts = {t: spark.table(f"{DATABASE}.silver_{t}").count() for t in SILVER_TABLES}
print("Silver row counts:", counts)
print("\nCompare with PostgreSQL:")
print("  SELECT (SELECT count(*) FROM customers)   AS customers,")
print("         (SELECT count(*) FROM orders)      AS orders,")
print("         (SELECT count(*) FROM order_items) AS order_items;")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. Duplicate checks

# COMMAND ----------

bronze_total = spark.table(BRONZE).count()
bronze_distinct = spark.table(BRONZE).select("event_id").distinct().count()

print(f"Bronze rows={bronze_total}  distinct event_id={bronze_distinct}  "
      f"duplicates={bronze_total - bronze_distinct}")
assert bronze_total == bronze_distinct, "duplicate Bronze events"

for table in SILVER_TABLES:
    total = spark.table(f"{DATABASE}.silver_{table}").count()
    distinct = spark.table(f"{DATABASE}.silver_{table}").select("id").distinct().count()
    print(f"Silver {table:<12} rows={total:<5} distinct id={distinct:<5} duplicates={total - distinct}")
    assert total == distinct, f"duplicate keys in silver_{table}"

print("\nall dedup checks passed")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Trace one row end to end
# MAGIC
# MAGIC Every Silver row keeps `_lsn` and `_op`. Look that key up in Bronze and you can read
# MAGIC the exact Debezium event that produced it — the lineage the assignment asks for.

# COMMAND ----------

target = spark.sql(f"""
    SELECT id, full_name, status, _op, _lsn, _applied_ts
    FROM {DATABASE}.silver_customers
    ORDER BY _applied_ts DESC
    LIMIT 1
""")
display(target)

pk = target.collect()[0]["id"] if target.count() else None

if pk:
    display(spark.sql(f"""
        SELECT op, lsn, kafka_offset, event_ts_ms, ingest_ts, payload
        FROM {BRONZE}
        WHERE table_name = 'customers' AND pk = '{pk}'
        ORDER BY lsn
    """))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 5. Delta history — proof the MERGE really ran
# MAGIC
# MAGIC `operationMetrics` shows how many rows each `MERGE` inserted, updated and deleted.

# COMMAND ----------

for table in SILVER_TABLES:
    print(f"--- silver_{table} ---")
    spark.sql(f"DESCRIBE HISTORY {DATABASE}.silver_{table} LIMIT 5") \
         .selectExpr("version", "timestamp", "operation",
                     "operationParameters.predicate AS merge_predicate",
                     "operationMetrics") \
         .show(truncate=False)
