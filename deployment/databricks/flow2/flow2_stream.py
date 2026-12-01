"""
Flow 2 - Kafka connector + Spark Structured Streaming -> Bronze -> Silver.

Containerised twin of `notebooks/02_flow2_bronze_kafka_stream.py` and
`notebooks/03_flow2_silver_merge.py`, so the exact same logic can be proven on
this machine. On Databricks you run the notebooks; here you run this script.

    spark-submit flow2_stream.py --mode both

Stages
    bronze : Kafka -> Delta, checkpointed, op metadata lifted from the Debezium
             envelope, deduplicated on event_id.
    silver : Bronze -> Delta, MERGE per primary key in LSN order. `u`/`c` upsert,
             `d` deletes, and an event only wins when its LSN is not older than
             what the target already holds.
"""

from __future__ import annotations

import argparse
import os
import sys

from pyspark.sql import SparkSession, Window
from pyspark.sql import functions as F
from delta.tables import DeltaTable

BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP", "cdc-kafka:9092")
TOPICS = os.getenv("KAFKA_TOPICS", "cdc.public.customers,cdc.public.orders,cdc.public.order_items")
ROOT = os.getenv("LAKEHOUSE_ROOT", "/lakehouse")
FLOW = os.getenv("FLOW", "flow2")

BRONZE_PATH = f"{ROOT}/{FLOW}/bronze/cdc_events"
CHECKPOINT_BRONZE = f"{ROOT}/{FLOW}/_checkpoints/bronze"
CHECKPOINT_SILVER = f"{ROOT}/{FLOW}/_checkpoints/silver"
SILVER_PATH = f"{ROOT}/{FLOW}/silver"

# Relational types declared explicitly - the schema-mapping step.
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


def build_spark() -> SparkSession:
    return (SparkSession.builder
            .appName("cdc-lakehouse-flow2")
            .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
            .config("spark.sql.catalog.spark_catalog",
                    "org.apache.spark.sql.delta.catalog.DeltaCatalog")
            .config("spark.sql.shuffle.partitions", "4")
            .config("spark.databricks.delta.retentionDurationCheck.enabled", "false")
            .config("spark.ui.enabled", "false")
            .getOrCreate())


# --------------------------------------------------------------- bronze ---
def run_bronze(spark: SparkSession) -> None:
    value = F.col("value").cast("string")

    stream = (spark.readStream
              .format("kafka")
              .option("kafka.bootstrap.servers", BOOTSTRAP)
              .option("subscribe", TOPICS)
              .option("startingOffsets", "earliest")
              .option("maxOffsetsPerTrigger", 500)
              .option("failOnDataLoss", "false")
              .load()
              .select(
                  F.concat_ws("-", F.col("topic"), F.col("partition"), F.col("offset"))
                   .alias("event_id"),
                  F.get_json_object(value, "$.op").alias("op"),
                  F.get_json_object(value, "$.source.table").alias("table_name"),
                  F.coalesce(F.get_json_object(value, "$.after.id"),
                             F.get_json_object(value, "$.before.id")).alias("pk"),
                  F.get_json_object(value, "$.source.lsn").cast("long").alias("lsn"),
                  F.get_json_object(value, "$.ts_ms").cast("long").alias("event_ts_ms"),
                  F.current_timestamp().alias("ingest_ts"),
                  F.col("topic").alias("kafka_topic"),
                  F.col("partition").alias("kafka_partition"),
                  F.col("offset").alias("kafka_offset"),
                  value.alias("payload"))
              .where(F.col("op").isin("r", "c", "u", "d"))
              .dropDuplicates(["event_id"]))

    (stream.writeStream
     .format("delta")
     .option("checkpointLocation", CHECKPOINT_BRONZE)
     .outputMode("append")
     .trigger(availableNow=True)
     .start(BRONZE_PATH)
     .awaitTermination())

    print(f"bronze: {spark.read.format('delta').load(BRONZE_PATH).count()} event(s) at {BRONZE_PATH}")


# --------------------------------------------------------------- silver ---
def latest_per_key(events):
    w = Window.partitionBy("pk").orderBy(F.col("lsn").desc_nulls_last())
    return (events.withColumn("rn", F.row_number().over(w))
            .where("rn = 1")
            .drop("rn"))


def typed_rows(events, ddl: str, casts: dict[str, str]):
    json_col = (F.when(F.col("op") == "d", F.get_json_object("payload", "$.before"))
                .otherwise(F.get_json_object("payload", "$.after")))
    parsed = (events.withColumn("row_json", json_col)
              .select("op", "lsn", F.from_json("row_json", ddl).alias("r"))
              .select("op", "lsn", "r.*"))
    for column, target_type in casts.items():
        parsed = parsed.withColumn(column, F.col(column).cast(target_type))
    return parsed.where(F.col("id").isNotNull())


def merge_table(spark: SparkSession, table: str, batch_df) -> None:
    ddl, casts = TABLES[table]
    path = f"{SILVER_PATH}/{table}"
    target_exists = DeltaTable.isDeltaTable(spark, path)

    events = latest_per_key(batch_df.where(F.col("table_name") == table))

    upserts = (typed_rows(events.where(F.col("op").isin("r", "c", "u")), ddl, casts)
               .withColumn("_lsn", F.col("lsn"))
               .withColumn("_op", F.col("op"))
               .withColumn("_applied_ts", F.current_timestamp()))

    if upserts.limit(1).count() > 0:
        if target_exists:
            (DeltaTable.forPath(spark, path).alias("t")
             .merge(upserts.alias("s"), "t.id = s.id")
             .whenMatchedUpdateAll(condition="s._lsn >= t._lsn")
             .whenNotMatchedInsertAll()
             .execute())
        else:
            upserts.write.format("delta").mode("append").save(path)
            target_exists = True

    deletes = (typed_rows(events.where(F.col("op") == "d"), ddl, casts)
               .select(F.col("id"), F.col("lsn").alias("_lsn")))

    if target_exists and deletes.limit(1).count() > 0:
        (DeltaTable.forPath(spark, path).alias("t")
         .merge(deletes.alias("s"), "t.id = s.id")
         .whenMatchedDelete(condition="s._lsn >= t._lsn")
         .execute())


def run_silver(spark: SparkSession) -> None:
    def apply_batch(batch_df, batch_id: int) -> None:
        batch_df.persist()
        try:
            for table in TABLES:
                if batch_df.where(F.col("table_name") == table).limit(1).count() == 0:
                    continue
                merge_table(spark, table, batch_df)
        finally:
            batch_df.unpersist()

    (spark.readStream.format("delta").load(BRONZE_PATH)
     .writeStream
     .foreachBatch(apply_batch)
     .option("checkpointLocation", CHECKPOINT_SILVER)
     .outputMode("append")
     .trigger(availableNow=True)
     .start()
     .awaitTermination())

    for table in TABLES:
        path = f"{SILVER_PATH}/{table}"
        if DeltaTable.isDeltaTable(spark, path):
            print(f"silver_{table}: {spark.read.format('delta').load(path).count()} row(s)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["bronze", "silver", "both"], default="both")
    args = parser.parse_args()

    spark = build_spark()
    try:
        if args.mode in ("bronze", "both"):
            run_bronze(spark)
        if args.mode in ("silver", "both"):
            run_silver(spark)
    finally:
        spark.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
