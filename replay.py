#!/usr/bin/env python3
"""Offline replay of the exported Heleket webhook delivery set.

The script reads the dataset in ``fixtures/`` and re-processes the
delivery stream the way the integration worker did:

    invoice -> signed webhook deliveries (with duplicates) -> fulfilment ledger

Nothing outside the repository is touched: no API calls, no writes, the
standard library only. A run is deterministic and ends with ``Result:
PASS`` on this delivery set.

Usage:
    python replay.py
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"

# Signing key of the exported dataset. It is published with the set
# on purpose and is not a production secret.
DEMO_API_KEY = "b41d8f6c2a97e3501d4f8c6b3e09a752"

# Minimum the archived invoice form itself accepts: an amount below it
# is rejected before an invoice exists, so the records must never carry
# one either.
MIN_INVOICE_AMOUNT = Decimal("1.00")


def compact(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def compute_sign(payload: dict) -> str:
    encoded = base64.b64encode(compact(payload).encode("utf-8")).decode("ascii")
    return hashlib.md5((encoded + DEMO_API_KEY).encode("utf-8")).hexdigest()


def read_invoices() -> list[dict]:
    with (FIXTURES / "invoices.json").open("r", encoding="utf-8") as fh:
        return json.load(fh)


def read_deliveries() -> list[dict]:
    rows = []
    with (FIXTURES / "webhook-deliveries.ndjson").open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                rows.append(json.loads(line))
    return rows


def read_expected_ledger() -> list[dict]:
    with (FIXTURES / "ledger.csv").open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def collect_final_paid(deliveries: list[dict]) -> dict[str, set]:
    """Map every paid order to the event ids its final paid deliveries use."""
    final_paid_ids: dict[str, set] = {}
    for delivery in deliveries:
        event = delivery["payload"]
        if event["payment_status"] == "paid" and event["is_final"]:
            final_paid_ids.setdefault(event["order_id"], set()).add(event["event_id"])
    return final_paid_ids


def main() -> int:
    invoices = read_invoices()
    deliveries = read_deliveries()
    problems: list[str] = []
    final_paid_ids = collect_final_paid(deliveries)

    print(f"Delivery set: {len(invoices)} invoices, {len(deliveries)} webhook deliveries")
    print()

    print("Signatures")
    valid = 0
    for delivery in deliveries:
        if delivery.get("sign") == compute_sign(delivery["payload"]):
            valid += 1
        else:
            problems.append(f"{delivery['event_id']} at {delivery['delivered_at']} does not verify")
    print(f"    {valid}/{len(deliveries)} deliveries carry a valid "
          f"md5(base64(json) + api_key) signature")
    print()

    # Structural asserts: the properties the README documents about this
    # export must hold, and a run over a set that lost one of them has to
    # fail, not pass silently.
    print("Dataset checks")
    short_windows = [invoice["order_id"] for invoice in invoices
                     if parse_ts(invoice["expired_at"]) <= parse_ts(invoice["created_at"])]
    if short_windows:
        problems.append("zero-length invoice window in " + ", ".join(short_windows))
        print(f"    invoice window:                FAIL, zero-length in "
              f"{', '.join(short_windows)}")
    else:
        print("    invoice window:                ok, every record opens for more than zero")

    undersized = [invoice["order_id"] for invoice in invoices
                  if Decimal(invoice["amount"]) < MIN_INVOICE_AMOUNT]
    if undersized:
        problems.append("invoice below the form minimum in " + ", ".join(undersized))
        print(f"    invoice amounts:               FAIL, below the minimum in "
              f"{', '.join(undersized)}")
    else:
        print("    invoice amounts:               ok, none below the minimum of the archived form")

    event_counts = Counter(delivery["event_id"] for delivery in deliveries)
    resends = sorted(event_id for event_id, count in event_counts.items() if count > 1)
    if resends:
        print(f"    duplicate coverage:            ok, resend of {resends[0]} "
              f"({event_counts[resends[0]]} deliveries) present")
    else:
        problems.append("duplicate coverage: no resend, every event_id delivered exactly once")
        print("    duplicate coverage:            FAIL, no event_id delivered twice")

    concurrent = sorted(order_id for order_id, ids in final_paid_ids.items() if len(ids) > 1)
    if concurrent:
        print(f"                                   concurrent duplicate present "
              f"({', '.join(concurrent)} spans {len(final_paid_ids[concurrent[0]])} event ids)")
    else:
        problems.append("duplicate coverage: no concurrent duplicate, every paid order "
                        "sits on a single event_id")
        print("                                   concurrent duplicate absent")
    print()

    print("Replay")
    seen: set[str] = set()
    fulfilled: dict[str, dict] = {}
    ledger: list[dict] = []

    for delivery in deliveries:
        event = delivery["payload"]
        order_id = event["order_id"]
        state = f"{event['payment_status']}/is_final={str(event['is_final']).lower()}"

        if event["event_id"] in seen:
            print(f"    {order_id:<15} {state:<22} {event['event_id']}  skip: resend of a delivered event_id")
        elif order_id in fulfilled:
            print(f"    {order_id:<15} {state:<22} {event['event_id']}  skip: order already fulfilled")
        else:
            if event["payment_status"] == "paid" and event["is_final"]:
                fulfilled[order_id] = event
                ledger.append({
                    "ts": delivery["delivered_at"],
                    "order_id": order_id,
                    "invoice_uuid": event["invoice_id"],
                    "event_id": event["event_id"],
                    "action": "deliver",
                    "txid": event["txid"] or "",
                    "merchant_amount": event["merchant_amount"] or "",
                    "currency": event["currency"],
                    "note": "delivered by webhook",
                })
                print(f"    {order_id:<15} {state:<22} {event['event_id']}  fulfilled")
            elif event["payment_status"] == "fail" and event["is_final"]:
                print(f"    {order_id:<15} {state:<22} {event['event_id']}  recorded final failure")
            else:
                print(f"    {order_id:<15} {state:<22} {event['event_id']}  recorded, not final")
        seen.add(event["event_id"])
    print()

    print("Final paid deliveries per order")
    for order_id, ids in sorted(final_paid_ids.items()):
        count = sum(1 for d in deliveries if d["payload"]["order_id"] == order_id
                    and d["payload"]["payment_status"] == "paid" and d["payload"]["is_final"])
        plural = "y" if count == 1 else "ies"
        ids_word = "id" if len(ids) == 1 else "ids"
        print(f"    {order_id}: {count} final paid deliver{plural} across {len(ids)} event {ids_word}, "
              f"event-id-only dedupe would fulfil {len(ids)}x, order-level: 1x")
    print()

    print("Comparison with the invoice records")
    by_order = {invoice["order_id"]: invoice for invoice in invoices}
    paid_orders = {o for o, inv in by_order.items()
                   if inv["payment_status"] == "paid" and inv["is_final"]}
    failed_orders = {o for o, inv in by_order.items()
                     if inv["payment_status"] == "fail" and inv["is_final"]}
    open_orders = set(by_order) - paid_orders - failed_orders

    print(f"    fulfilled orders:              {sorted(fulfilled)}")
    print(f"    paid in the invoice records:   {sorted(paid_orders)}")
    print(f"    failed, no fulfilment:         {sorted(failed_orders)} (txid absent)")
    print(f"    still open at export:          {sorted(open_orders)} (wait, is_final=false)")

    if fulfilled.keys() != paid_orders:
        problems.append("fulfilled orders do not match the paid invoice records")
    for order_id in sorted(paid_orders):
        row = ledger[[r["order_id"] for r in ledger].index(order_id)]
        invoice = by_order[order_id]
        if row["txid"] != (invoice["txid"] or "") or row["merchant_amount"] != invoice["merchant_amount"]:
            problems.append(f"{order_id}: ledger row disagrees with the invoice record")

    expected = read_expected_ledger()
    computed = [{k: row[k] for k in expected[0]} for row in ledger]
    if computed != expected:
        problems.append("replayed ledger differs from fixtures/ledger.csv")
    print(f"    fixtures/ledger.csv:           {len(expected)} rows, "
          f"matches the replay: {'yes' if computed == expected else 'no'}")
    print()

    if problems:
        for problem in problems:
            print(f"    MISMATCH: {problem}")
        print("Result: FAIL")
        return 1
    print("Result: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
