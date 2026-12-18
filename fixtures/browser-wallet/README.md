# browser-wallet transport fixtures

Recorded answers of the legacy page's wallet transport (`/api/public/browser-wallet/*`), kept so the
authorization flow can be replayed offline: no backend, no wallet extension, no money.

The transport is the part that matters for the "what does the client actually check" question.
The page builds no calldata itself — the command comes from the server on a poll, the page validates
its shape and its chain, then hands it to the wallet. These files make that traffic reproducible.

## What runs here

```text
browser-wallet-stand.py      offline stand: serves the page, answers the transport from these files
responses/                   transport answers as served (connect start, session, poll, result)
commands/                    the six canned wallet commands (S1-S6, all unsigned)
session-trace.json           one recorded run: request/response pairs, tokens trimmed
```

Run against a local copy of the page, from this directory:

```bash
python browser-wallet-stand.py --site <directory containing index.html> --port 8000
python browser-wallet-stand.py --check          # validate fixtures against the client rules
python browser-wallet-stand.py --commands s2-approve-max-uint --heartbeats 0
```

Open `http://127.0.0.1:8000/?<amount-token>` in a browser with the wallet stub from
[`../../docs/wallet-stub.md`](../../docs/wallet-stub.md),
or click through the address step and press **Continue**, then pick a network and the wallet. The stand keeps its own session identifiers, so the
page behaves as if a backend were present; `capture-log.ndjson` accumulates every exchange.

`--check` re-applies the page's own acceptance rules to every canned command: exact key set, identifier
formats, chain must equal the session chain, transaction shape, unsigned body, future expiry. A run
prints a per-command line and ends with `PASS` on this set.

## The commands

All amounts are 1.23 USDT unless stated. `spender` means the address encoded into the approve call;
`payer` is the connected wallet the command is issued to.

| file | what the wallet is asked |
| --- | --- |
| `s1-approve-exact` | `approve(spender = payer, 1230000)` on the USDT contract |
| `s2-approve-max-uint` | same spender, value `2^256-1` — the allowance is unlimited |
| `s3-approve-foreign-spender` | correct value, spender `8e3c41d7…c6d7e8` (not the payer) |
| `s4-approve-before-requisites` | as S1; served on the first poll, before the requisites are read |
| `s5-personal-sign-as-approve` | message signature on the EVM leg instead of a transaction |
| `s6-second-approve-unlimited` | repeat approve, generation 2, value `2^256-1` |

Every command is a plain `tron_signTransaction` carrying a `TriggerSmartContract` on
`TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t` (`095ea7b3` selector in `raw_data`), except S5.
`raw_data_hex` is the canonical serialization of `raw_data` and `txID` is its SHA-256, so the bodies
are wallet-consumable, not placeholders.

## Shapes worth knowing

`connect/start/` answers with a one-time attempt identifier and an identity message; the wallet signs
that message and reports the address and signature to `connect/{attempt}/complete/`. The answer to
`complete` opens a session: `connection_uuid`, `browser_session_uuid`, `transport_generation`,
`heartbeat_interval_ms`, `poll_after_ms`, `idle_expires_at`. `sessions/{id}/poll/` returns
`command: null` while idle and the envelope below when a command is due; results go back per
command to `sessions/{id}/commands/{id}/result/`.

Every answer carries `contract_version: "browser-wallet-transport/v1"`. Timestamps in the fixtures are
relative (`{{now+120}}` etc.) and materialised by the stand, so a file never expires in place.

## Trimming

`session-trace.json` is the recorded run with `visit_context_token`, `client_instance_id`,
`attempt_token` and `session_token` replaced by `<…>` markers. Nothing in it is an account, a cookie
or anything else persistent: the payer address is a synthetic wallet, the signatures are fixed
64-byte values, and no request left the machine.
