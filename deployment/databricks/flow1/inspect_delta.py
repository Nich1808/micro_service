"""Print a summary of the local lakehouse: Bronze events per op, Silver rows, dedup."""

from __future__ import annotations

import os
import sys
from collections import Counter

from deltalake import DeltaTable

ROOT = os.getenv("LAKEHOUSE_ROOT", "/lakehouse")
TABLES = ["customers", "orders", "order_items"]
# The customer the demo INSERTs/UPDATES (see Part F of the demo guide).
DEMO_EMAIL = os.getenv("DEMO_CUSTOMER_EMAIL", "lakehouse.demo@example.com")


def table_counts(path: str) -> tuple[int, Counter, int]:
    table = DeltaTable(path).to_pyarrow_table()
    ops = Counter(table.column("op").to_pylist()) if "op" in table.column_names else Counter()
    ids = table.column("id").to_pylist() if "id" in table.column_names else []
    return table.num_rows, ops, len(ids) - len(set(ids))


def main() -> int:
    print("=" * 68)
    print("BRONZE")
    print("=" * 68)
    for flow in ("flow1", "flow2"):
        path = f"{ROOT}/{flow}/bronze/cdc_events"
        try:
            total, ops, _ = table_counts(path)
        except Exception:  # noqa: BLE001 - flow not run yet
            print(f"  {flow}: no bronze table yet ({path})")
            continue
        summary = "  ".join(f"{op}={n}" for op, n in sorted(ops.items()))
        print(f"  {flow:<6} events={total:<4} {summary}")

    print()
    print("=" * 68)
    print("SILVER (current state per table)")
    print("=" * 68)
    grand = 0
    for table in TABLES:
        path = f"{ROOT}/flow2/silver/{table}"
        try:
            rows, _, dupes = table_counts(path)
        except Exception:  # noqa: BLE001
            print(f"  silver_{table:<12} missing")
            continue
        grand += rows
        print(f"  silver_{table:<12} rows={rows:<4} duplicate ids={dupes}")
    print(f"  {'total':<19} rows={grand}")

    print()
    print("=" * 68)
    print("DEDUP")
    print("=" * 68)
    for flow in ("flow1", "flow2"):
        path = f"{ROOT}/{flow}/bronze/cdc_events"
        try:
            table = DeltaTable(path).to_pyarrow_table()
        except Exception:  # noqa: BLE001
            continue
        ids = table.column("event_id").to_pylist()
        print(f"  {flow:<6} distinct event_id={len(set(ids))} rows={len(ids)} "
              f"duplicates={len(ids) - len(set(ids))}")

    return customer_verification()


def customer_verification() -> int:
    """Report the demo customer's real state in Silver; SUCCESS only if BLOCKED."""
    print()
    print("=" * 36)
    print("CUSTOMER UPDATE VERIFICATION")
    print("=" * 36)
    try:
        rows = DeltaTable(f"{ROOT}/flow2/silver/customers").to_pyarrow_table().to_pylist()
    except Exception:  # noqa: BLE001 - Flow 2 has not run
        print(f"  silver_customers missing - run Flow 2 first")
        print("Update Verification: FAILED")
        return 1

    row = next((r for r in rows if r.get("email") == DEMO_EMAIL), None)
    if row is None:
        print(f"  no customer with email={DEMO_EMAIL}")
        print("Update Verification: FAILED")
        return 1

    status = row.get("status")
    print(f"Customer ID: {row.get('id')}")
    print(f"Current Status: {status}")
    passed = status == "BLOCKED"
    print(f"Update Verification: {'SUCCESS' if passed else 'FAILED'}")
    return 0 if passed else 1


if __name__ == "__main__":
    code = main()
    # pyarrow/deltalake can segfault in interpreter shutdown on this platform;
    # exit explicitly so the process returns the code we actually computed.
    sys.stdout.flush()
    os._exit(code)
