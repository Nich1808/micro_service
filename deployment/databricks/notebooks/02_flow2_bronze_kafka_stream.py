# Databricks notebook source
dbutils.widgets.text("kafka_bootstrap", "cdc-kafka:9092", "Kafka bootstrap servers")
dbutils.widgets.text("topics", "cdc.public.customers,cdc.public.orders,cdc.public.order_items", "Topics")
dbutils.widgets.text("base_path", "/tmp/cdc_lakehouse/flow2", "Base path (DBFS)")
dbutils.widgets.text("database", "cdc_flow2", "Database")
dbutils.widgets.dropdown("trigger", "availableNow", ["availableNow", "processingTime"],
                         "Trigger (availableNow = drain then stop)")
dbutils.widgets.text("processing_time", "10 seconds", "processingTime interval")

KAFKA_BOOTSTRAP = dbutils.widgets.get("kafka_bootstrap")
TOPICS = dbutils.widgets.get("topics")
BASE_PATH = dbutils.widgets.get("base_path").rstrip("/")
DATABASE = dbutils.widgets.get("database")
TRIGGER = dbutils.widgets.get("trigger")
PROCESSING_TIME = dbutils.widgets.get("processing_time")

BRONZE_TABLE = f"{DATABASE}.bronze_cdc_events"
CHECKPOINT = f"{BASE_PATH}/_checkpoints/bronze"
print(f"broker={KAFKA_BOOTSTRAP}\ntopics={TOPICS}\nbronze={BRONZE_TABLE}\ncheckpoint={CHECKPOINT}")



from pyspark.sql import functions as F

raw = (spark.readStream
       .format("kafka")
       .option("kafka.bootstrap.servers", KAFKA_BOOTSTRAP)
       .option("subscribe", TOPICS)
       .option("startingOffsets", "earliest")
       .option("maxOffsetsPerTrigger", 500)
       .option("failOnDataLoss", "false")
       .load())

display(raw.selectExpr("topic", "partition", "offset", "timestamp", "CAST(value AS STRING) AS value")
        .limit(3))



value = F.col("value").cast("string")

bronze_stream = (raw.select(
    F.concat_ws("-", F.col("topic"), F.col("partition"), F.col("offset")).alias("event_id"),
    F.get_json_object(value, "$.op").alias("op"),
    F.get_json_object(value, "$.source.table").alias("table_name"),
    F.coalesce(
        F.get_json_object(value, "$.after.id"),
        F.get_json_object(value, "$.before.id"),
    ).alias("pk"),
    F.get_json_object(value, "$.source.lsn").cast("long").alias("lsn"),
    F.get_json_object(value, "$.ts_ms").cast("long").alias("event_ts_ms"),
    F.current_timestamp().alias("ingest_ts"),
    F.col("topic").alias("kafka_topic"),
    F.col("partition").alias("kafka_partition"),
    F.col("offset").alias("kafka_offset"),
    value.alias("payload"),
)
    # Tombstones (value = null) and TRUNCATE carry no row payload.
    .where(F.col("op").isin("r", "c", "u", "d"))
    # In-stream dedup: the same event can only legitimately appear once.
    .dropDuplicates(["event_id"]))




spark.sql(f"CREATE DATABASE IF NOT EXISTS {DATABASE} LOCATION '{BASE_PATH}/warehouse/{DATABASE}'")

writer = (bronze_stream.writeStream
          .format("delta")
          .option("checkpointLocation", CHECKPOINT)
          .option("mergeSchema", "true")
          .partitionBy("table_name")
          .outputMode("append")
          .queryName("bronze_cdc_events"))

writer = (writer.trigger(availableNow=True) if TRIGGER == "availableNow"
          else writer.trigger(processingTime=PROCESSING_TIME))

query = writer.toTable(BRONZE_TABLE)
print("stream started:", query.id)
query.awaitTermination()

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Verify the Bronze layer

# COMMAND ----------

display(spark.sql(f"""
    SELECT op, table_name, COUNT(*) AS events,
           COUNT(DISTINCT pk) AS distinct_rows,
           MAX(kafka_offset) AS max_offset
    FROM {BRONZE_TABLE}
    GROUP BY op, table_name
    ORDER BY table_name, op
"""))




display(dbutils.fs.ls(CHECKPOINT))



total = spark.table(BRONZE_TABLE).count()
distinct = spark.table(BRONZE_TABLE).select("event_id").distinct().count()
print(f"rows={total}  distinct event_id={distinct}  duplicates={total - distinct}")
assert total == distinct, "duplicate Bronze rows detected"
