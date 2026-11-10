#!/bin/bash
set -euo pipefail

ORDERS_FILE="${ORDERS_FILE:-/app/orders.csv}"
RESULT_FILE="${RESULT_FILE:-/app/result.json}"
export ORDERS_FILE RESULT_FILE

python3 - <<'PY'
import csv
import json
import os

matches = []
with open(os.environ["ORDERS_FILE"], newline="", encoding="utf-8") as handle:
    for row in csv.DictReader(handle):
        if row["status"] == "pending" and int(row["age_days"]) >= 7:
            matches.append(row)

result = {
    "order_ids": sorted(row["order_id"] for row in matches),
    "total_amount_cents": sum(int(row["amount_cents"]) for row in matches),
}

with open(os.environ["RESULT_FILE"], "w", encoding="utf-8") as handle:
    json.dump(result, handle)
    handle.write("\n")
PY