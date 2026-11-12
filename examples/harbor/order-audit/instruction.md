# Audit unfulfilled orders

The file `/app/orders.csv` contains the order backlog. Its header row is:

```
order_id,status,age_days,amount_cents
```

Each following row is one order. `status` is a text field such as `pending`,
`shipped`, or `cancelled`; `age_days` is the number of whole days the order has
been open; `amount_cents` is the order value in integer cents.

An order needs escalation when **both** of these are true:

- its `status` is exactly `pending`, and
- its `age_days` is **at least 7**.

## Deliverable

Write a JSON object to `/app/result.json` with exactly these two keys:

| Key | Type | Meaning |
| --- | --- | --- |
| `order_ids` | array of strings | The `order_id` values of all orders needing escalation, sorted in ascending lexicographic (string) order. |
| `total_amount_cents` | number | The sum of `amount_cents` over exactly those orders, as a whole number (no fractional part). |

Example shape (placeholder values only — not the answer):

```json
{"order_ids": ["<order_id>", "<order_id>"], "total_amount_cents": 0}
```

Requirements:

- Read the orders from `/app/orders.csv`; do not hardcode results.
- The output must be valid JSON at `/app/result.json` and contain only the two
  keys above.
- `total_amount_cents` must be a JSON number, not a string.
- If no order matches, write an empty `order_ids` array and a total of `0`.
- Leave `/app/orders.csv` unchanged: it is the source of record, and a modified
  backlog fails the task.
- Use whatever implementation you prefer; apart from that, the task is graded on
  the contents of `/app/result.json`.