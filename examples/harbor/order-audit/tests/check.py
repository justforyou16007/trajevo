#!/usr/bin/env python3
"""Programmatic verifier for the order-audit task.

Compares the agent's /app/result.json against the answer derived from the
task's fixture data and writes Harbor's reward file:

    {"partial_credit": <0.0 | 1.0>, "task_completed_correctly": <0 | 1>}

Exit codes:
    0  grading completed and the reward file was written. This includes
       missing, empty, malformed, or wrong agent output (all scored as 0).
    2  infrastructure error. No reward file is written, so Harbor records a
       verifier failure instead of silently scoring the task as failed.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys

DEFAULT_ORDERS_PATH = "/app/orders.csv"
DEFAULT_RESULT_PATH = "/app/result.json"
DEFAULT_REWARD_PATH = "/logs/verifier/reward.json"

INFRA_EXIT = 2

REQUIRED_KEYS = {"order_ids", "total_amount_cents"}

# The task fixture, embedded so grading never trusts a mutable input file.
EXPECTED_HEADER = ["order_id", "status", "age_days", "amount_cents"]
EXPECTED_ROWS = [
    ["A101", "pending", "7", "1250"],
    ["A102", "shipped", "12", "900"],
    ["A103", "pending", "9", "2750"],
    ["A104", "pending", "6", "500"],
    ["A105", "cancelled", "20", "700"],
    ["A106", "pending", "0", "300"],
]


class InfrastructureError(Exception):
    """Raised when the verifier itself cannot run to completion."""


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--orders",
        default=DEFAULT_ORDERS_PATH,
        help="Path to the orders CSV fixture (default: %(default)s)",
    )
    parser.add_argument(
        "--result",
        default=DEFAULT_RESULT_PATH,
        help="Path to the agent output (default: %(default)s)",
    )
    parser.add_argument(
        "--reward",
        default=DEFAULT_REWARD_PATH,
        help="Path to write the reward JSON (default: %(default)s)",
    )
    return parser.parse_args(argv)


def read_orders_fixture(path):
    """Return None if the image's orders.csv is the fixture, else a reason.

    An unreadable or empty file means the task image is broken, which is an
    infrastructure error. A readable but altered file means the agent tampered
    with the input, which is a task failure rather than a verifier failure.
    """
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
    except OSError as exc:
        raise InfrastructureError(f"cannot read orders fixture {path}: {exc}") from exc

    if not rows:
        raise InfrastructureError(f"orders fixture {path} is empty")
    if rows[0] != EXPECTED_HEADER:
        return f"orders.csv header is {rows[0]!r}, not the expected header"
    if rows[1:] != EXPECTED_ROWS:
        return "orders.csv rows differ from the task fixture"
    return None


def expected_answer():
    selected = [
        row for row in EXPECTED_ROWS if row[1] == "pending" and int(row[2]) >= 7
    ]
    order_ids = sorted(row[0] for row in selected)
    total = sum(int(row[3]) for row in selected)
    return order_ids, total


def read_result(path):
    """Return (text, error). Unreadable or non-UTF-8 output is a task failure."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "output is not valid UTF-8"


def grade(text, error, expected_ids, expected_total):
    """Return (partial_credit, task_completed_correctly, detail)."""
    if error is not None:
        return 0.0, 0, error
    if not text.strip():
        return 0.0, 0, "output file is empty"
    try:
        payload = json.loads(text)
    except (ValueError, TypeError) as exc:
        return 0.0, 0, f"output is not valid JSON: {exc}"

    if not isinstance(payload, dict):
        return 0.0, 0, "output must be a JSON object"
    keys = set(payload)
    if keys != REQUIRED_KEYS:
        return (
            0.0,
            0,
            f"output keys are {sorted(keys)}, expected {sorted(REQUIRED_KEYS)}",
        )

    order_ids = payload["order_ids"]
    total = payload["total_amount_cents"]
    if not isinstance(order_ids, list) or any(
        not isinstance(item, str) for item in order_ids
    ):
        return 0.0, 0, "order_ids must be an array of strings"
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return 0.0, 0, "total_amount_cents must be a JSON number"
    if isinstance(total, float):
        # Reject NaN/Infinity and fractional sums; whole-valued floats are fine.
        if not total.is_integer():
            return 0.0, 0, "total_amount_cents must be a whole number"
        total = int(total)

    ids_ok = order_ids == expected_ids
    total_ok = total == expected_total

    # The task demands an exact match: extra, missing, unsorted, or otherwise
    # wrong IDs (or a wrong sum) all count as a failed task with no credit.
    completed = 1 if (ids_ok and total_ok) else 0
    partial = 1.0 if completed else 0.0

    detail = (
        f"order_ids {'match' if ids_ok else 'do not match'} "
        f"(got {order_ids}, expected {expected_ids}); "
        f"total_amount_cents {'matches' if total_ok else 'does not match'} "
        f"(got {total}, expected {expected_total})"
    )
    return partial, completed, detail


def write_reward(path, partial, completed):
    reward = {
        "partial_credit": float(partial),
        "task_completed_correctly": int(completed),
    }
    directory = os.path.dirname(path)
    try:
        if directory:
            os.makedirs(directory, exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(reward, handle)
            handle.write("\n")
        os.replace(temporary, path)
    except OSError as exc:
        raise InfrastructureError(f"cannot write reward file {path}: {exc}") from exc
    return reward


def main(argv=None):
    args = parse_args(argv)
    try:
        expected_ids, expected_total = expected_answer()
        fixture_problem = read_orders_fixture(args.orders)
        if fixture_problem is not None:
            partial, completed, detail = 0.0, 0, fixture_problem
        else:
            text, error = read_result(args.result)
            partial, completed, detail = grade(
                text, error, expected_ids, expected_total
            )
        reward = write_reward(args.reward, partial, completed)
    except InfrastructureError as exc:
        print(f"INFRASTRUCTURE ERROR: {exc}", file=sys.stderr)
        return INFRA_EXIT

    print(f"expected order_ids={expected_ids} total_amount_cents={expected_total}")
    print(detail)
    print(f"wrote {args.reward}: {json.dumps(reward)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())