"""Assertions against the local lakehouse, used by verify.sh.

Bronze checks are used right after each change (Flow 1 output); Silver checks are
used after Flow 2 has materialised the events.
"""

from __future__ import annotations

import argparse
import os
import sys

from deltalake import DeltaTable

ROOT = os.getenv("LAKEHOUSE_ROOT", "/lakehouse")
LOOKUP = {"customers": "email", "orders": "order_number", "order_items": "product_name"}


def load_silver(table: str) -> list[dict]:
    return DeltaTable(f"{ROOT}/flow2/silver/{table}").to_pyarrow_table().to_pylist()


def load_bronze() -> list[dict]:
    return DeltaTable(f"{ROOT}/flow1/bronze/cdc_events").to_pyarrow_table().to_pylist()


def find(rows: list[dict], column: str, value: str) -> dict | None:
    for row in rows:
        if row.get(column) == value:
            return row
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--present", nargs=2, metavar=("TABLE", "VALUE"))
    parser.add_argument("--absent", nargs=2, metavar=("TABLE", "VALUE"))
    parser.add_argument("--field", nargs=3, metavar=("TABLE", "VALUE", "COLUMN=EXPECTED"))
    parser.add_argument("--count", nargs=2, metavar=("TABLE", "EXPECTED"))
    parser.add_argument("--bronze-latest-op", nargs=3, metavar=("TABLE", "PK", "EXPECTED"))
    parser.add_argument("--bronze-events", nargs=2, metavar=("TABLE", "MIN"))
    args = parser.parse_args()

    failures: list[str] = []

    if args.present:
        table, value = args.present
        column = LOOKUP[table]
        row = find(load_silver(table), column, value)
        if row:
            print(f"PASS silver_{table} contains {column}={value} (id={row.get('id')}, op={row.get('_op')})")
        else:
            failures.append(f"silver_{table} is missing {column}={value}")

    if args.absent:
        table, value = args.absent
        column = LOOKUP[table]
        if find(load_silver(table), column, value):
            failures.append(f"silver_{table} still contains {column}={value}")
        else:
            print(f"PASS silver_{table} no longer contains {column}={value}")

    if args.field:
        table, value, expression = args.field
        column, expected = expression.split("=", 1)
        row = find(load_silver(table), LOOKUP[table], value) or {}
        actual = row.get(column)
        if str(actual) == expected:
            print(f"PASS silver_{table}.{column} = {expected}")
        else:
            failures.append(f"silver_{table}.{column} is {actual!r}, expected {expected!r}")

    if args.count:
        table, expected = args.count
        actual = str(len(load_silver(table)))
        if actual == expected:
            print(f"PASS silver_{table} row count = {expected}")
        else:
            failures.append(f"silver_{table} row count is {actual}, expected {expected}")

    if args.bronze_latest_op:
        table, pk, expected = args.bronze_latest_op
        events = [r for r in load_bronze() if r["table_name"] == table and r["pk"] == pk]
        actual = max(events, key=lambda r: r["lsn"] or 0)["op"] if events else None
        if actual == expected:
            print(f"PASS bronze {table}/{pk[:8]} latest op = {expected} ({len(events)} event(s))")
        else:
            failures.append(f"bronze {table}/{pk[:8]} latest op is {actual!r}, expected {expected!r}")

    if args.bronze_events:
        table, minimum = args.bronze_events
        actual = len([r for r in load_bronze() if r["table_name"] == table])
        if actual >= int(minimum):
            print(f"PASS bronze {table} has {actual} event(s) >= {minimum}")
        else:
            failures.append(f"bronze {table} has {actual} event(s), expected at least {minimum}")

    for failure in failures:
        print(f"FAIL {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    code = main()
    # pyarrow/deltalake can segfault in interpreter shutdown on this platform.
    sys.stdout.flush()
    os._exit(code)
