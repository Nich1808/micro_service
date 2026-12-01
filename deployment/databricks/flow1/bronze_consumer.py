"""
Flow 1 - Python Kafka consumer that writes the Debezium CDC stream into a Delta
Bronze layer.

This is the containerised twin of `notebooks/01_flow1_python_consumer_bronze.py`.
It exists so the pipeline can be proven end-to-end on this machine (Databricks
Community Edition lives in the cloud and cannot reach this Docker network).
The transformation logic is identical; the notebook uses `kafka-python` and a
Delta MERGE, this one uses `confluent-kafka` (the same client as the CDC sink in
deployment/cdc) and a local dedup ledger.

Message contract - Kafka Connect runs JsonConverter with schemas disabled, so
every message is a plain Debezium envelope:

    {"before": {...}|null, "after": {...}|null, "source": {...}, "op": "c|u|d|r", "ts_ms": 1}

op semantics
    r = snapshot read   c = INSERT   u = UPDATE   d = DELETE   t = TRUNCATE

Guarantees
    * offset management  - auto-commit off, offsets committed only after the Delta
                           append succeeds (at-least-once).
    * duplicate handling - an event_id of topic-partition-offset is recorded in a
                           local ledger; replays are filtered out, so the append is
                           effectively-once.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any

import pyarrow as pa
from confluent_kafka import Consumer, KafkaError, KafkaException, TopicPartition
from deltalake import write_deltalake

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("bronze-flow1")

BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP", "cdc-kafka:9092")
TOPICS = [t.strip() for t in os.getenv(
    "KAFKA_TOPICS", "cdc.public.customers,cdc.public.orders,cdc.public.order_items",
).split(",") if t.strip()]
GROUP_ID = os.getenv("KAFKA_GROUP", "lakehouse-bronze-flow1")
ROOT = os.getenv("LAKEHOUSE_ROOT", "/lakehouse")
FLOW = os.getenv("FLOW", "flow1")
BRONZE_PATH = f"{ROOT}/{FLOW}/bronze/cdc_events"
LEDGER_PATH = f"{ROOT}/{FLOW}/_ledger.sqlite"
BATCH_MAX = int(os.getenv("BATCH_MAX", "200"))
LINGER_SECONDS = float(os.getenv("LINGER_SECONDS", "1.0"))
RUN_SECONDS = int(os.getenv("RUN_SECONDS", "0"))  # 0 = run until stopped

BRONZE_SCHEMA = pa.schema([
    ("event_id", pa.string()),
    ("op", pa.string()),
    ("table_name", pa.string()),
    ("pk", pa.string()),
    ("lsn", pa.int64()),
    ("event_ts_ms", pa.int64()),
    ("ingest_ts", pa.timestamp("us", tz="UTC")),
    ("kafka_topic", pa.string()),
    ("kafka_partition", pa.int32()),
    ("kafka_offset", pa.int64()),
    ("payload", pa.string()),
])

running = True
warned_topics: set[str] = set()


def _stop(signum, frame):  # noqa: ARG001
    global running
    running = False
    log.info("shutdown signal received, flushing")


def open_ledger() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    conn = sqlite3.connect(LEDGER_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS seen (event_id TEXT PRIMARY KEY, ts TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS offsets (tp TEXT PRIMARY KEY, next_offset INTEGER NOT NULL)")
    conn.commit()
    return conn


def to_row(topic: str, partition: int, offset: int, raw: bytes | None) -> dict[str, Any] | None:
    """Debezium envelope -> one Bronze row. None for tombstones / truncates."""
    if raw is None:
        return None
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        log.error("unparsable message on %s at offset %s, skipping", topic, offset)
        return None

    op = env.get("op")
    if op in (None, "t"):
        return None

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
        "ingest_ts": datetime.now(timezone.utc),
        "kafka_topic": topic,
        "kafka_partition": partition,
        "kafka_offset": offset,
        "payload": raw.decode("utf-8", errors="replace"),
    }


def write_batch(ledger: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Append new events as a Delta commit. Returns the number of rows written."""
    if not rows:
        return 0

    # Drop events already in the ledger (Kafka replay after a crash).
    unique: dict[str, dict[str, Any]] = {}
    for row in rows:
        unique.setdefault(row["event_id"], row)
    marks = ",".join("?" * len(unique))
    known = {r[0] for r in ledger.execute(
        f"SELECT event_id FROM seen WHERE event_id IN ({marks})", list(unique))}
    fresh = [row for event_id, row in unique.items() if event_id not in known]
    if not fresh:
        log.info("batch of %d already in the ledger, nothing to write", len(unique))
        return 0

    table = pa.Table.from_pylist(fresh, schema=BRONZE_SCHEMA)
    write_deltalake(BRONZE_PATH, table, mode="append")

    now = datetime.now(timezone.utc).isoformat()
    ledger.executemany(
        "INSERT OR IGNORE INTO seen (event_id, ts) VALUES (?, ?)",
        [(row["event_id"], now) for row in fresh],
    )
    ledger.commit()
    return len(fresh)


def remember_offsets(ledger: sqlite3.Connection, consumer: Consumer) -> None:
    """Record the next offset per partition in the ledger (audit trail)."""
    positions = consumer.position(consumer.assignment())
    if not positions:
        return
    ledger.executemany(
        "INSERT INTO offsets (tp, next_offset) VALUES (?, ?) "
        "ON CONFLICT(tp) DO UPDATE SET next_offset = excluded.next_offset",
        [(f"{tp.topic}:{tp.partition}", tp.offset) for tp in positions if tp.offset >= 0],
    )
    ledger.commit()


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    ledger = open_ledger()
    consumer = Consumer({
        "bootstrap.servers": BOOTSTRAP,
        "group.id": GROUP_ID,
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,   # commit manually, after the Delta write
        "max.poll.interval.ms": 300000,
    })
    consumer.subscribe(TOPICS)
    log.info("subscribed to %s as group %s -> %s", TOPICS, GROUP_ID, BRONZE_PATH)

    started = time.time()
    written = 0
    pending: list[dict[str, Any]] = []
    deadline = time.time() + LINGER_SECONDS

    try:
        while running and (RUN_SECONDS == 0 or (time.time() - started) < RUN_SECONDS):
            msg = consumer.poll(0.5)

            if msg is not None:
                if msg.error():
                    code = msg.error().code()
                    # Debezium topics appear only after the first snapshot.
                    if code in (KafkaError.UNKNOWN_TOPIC_OR_PART, KafkaError._PARTITION_EOF):
                        topic = msg.topic()
                        if topic and topic not in warned_topics:
                            warned_topics.add(topic)
                            log.warning("topic %s not created yet, waiting for the connector", topic)
                        continue
                    raise KafkaException(msg.error())

                try:
                    row = to_row(msg.topic(), msg.partition(), msg.offset(), msg.value())
                except Exception:  # noqa: BLE001 - one bad record must not kill the sink
                    log.exception("failed to parse %s at %s", msg.topic(), msg.offset())
                    row = None
                if row is not None:
                    pending.append(row)

                if len(pending) >= BATCH_MAX:
                    written += flush(ledger, consumer, pending)
                    pending.clear()
                    deadline = time.time() + LINGER_SECONDS
                continue

            if pending and time.time() >= deadline:
                written += flush(ledger, consumer, pending)
                pending.clear()
                deadline = time.time() + LINGER_SECONDS
    finally:
        try:
            if pending:
                written += flush(ledger, consumer, pending)
        finally:
            consumer.close()
            ledger.close()
            log.info("flow1 consumer stopped, %d event(s) written", written)
    return 0


def flush(ledger: sqlite3.Connection, consumer: Consumer, rows: list[dict[str, Any]]) -> int:
    try:
        n = write_batch(ledger, rows)
        remember_offsets(ledger, consumer)
        consumer.commit(asynchronous=False)  # only after the Delta commit exists
    except Exception:
        log.exception("Delta write failed, offsets NOT committed - events will be retried")
        raise
    log.info("BULK ok: %d new event(s) -> bronze/cdc_events", n)
    return n


if __name__ == "__main__":
    code = main()
    # pyarrow/deltalake can segfault in interpreter shutdown on this platform;
    # exit explicitly so the container reports a clean status.
    logging.shutdown()
    os._exit(code)
