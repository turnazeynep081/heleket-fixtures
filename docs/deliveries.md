# The delivery set

What the ten webhook deliveries in `fixtures/webhook-deliveries.ndjson`
cover, one pass through the payment contract of the archived build. The
invoice-side export of the same integration lives in
[heleket-invoice-archive](https://github.com/turnazeynep081/heleket-invoice-archive);
the two sets share the signing convention and the field vocabulary,
nothing else.

## The four orders

| order_id | amount | outcome in the records | deliveries |
| --- | --- | --- | --- |
| `ORD-2410-0642` | 24.00 USDT | paid, final | 5 |
| `ORD-2412-1930` | 75.00 USDT | paid, final, after an underpayment | 3 |
| `ORD-2502-0459` | 130.00 USDT | fail, final, no txid | 2 |
| `ORD-2502-0813` | 58.00 USDT | wait, not final, left open at export | 0 |

## What each path exercises

- `ORD-2410-0642` is the full lifecycle: `process`, then `check` with a
  txid, then `paid` with `is_final: true`. On top of that it carries the
  duplicate pair: a resend of the same `event_id` with a raised
  `updated_at` (which is why its `sign` differs and both copies verify)
  and a concurrent duplicate with a fresh `event_id`. Event-id-only
  deduplication fulfils the order twice; order-level deduplication
  fulfils it once, and that is the rule the replay encodes.
- `ORD-2412-1930` is the underpayment path: the payer sent less than
  required, the provider answered `wrong_amount_waiting` with
  `is_final: false` and no txid, and after the balance was completed the
  order closed with a single final `paid`.
- `ORD-2502-0459` is a final failure: `fail` with `is_final: true` and
  the txid absent — the chain transaction dropped. Fulfilment must not
  fire; `merchant_amount` stays `0.00`.
- `ORD-2502-0813` stayed open at export: no final delivery ever arrived
  while `expired_at` had already passed, so the record remains
  `wait` with `is_final: false`. Expiry on this contract is a field on
  the invoice, not a delivery of its own.

## Signature

Every delivery is signed `md5(base64(json) + api_key)` over the compact
JSON payload, the convention documented on the public webhook pages. The
signing key and the merchant identifier the set was issued under are
kept in `.env.example` and in `replay.py`; they are the staging values
as last configured, disabled at retirement.

See [webhook-events.md](https://github.com/turnazeynep081/heleket-invoice-archive/blob/main/docs/webhook-events.md)
in the archive repository for the event-by-event walkthrough of the
other export, including the resend and deduplication behaviour the 2024
worker got wrong before the 2025 fix.
