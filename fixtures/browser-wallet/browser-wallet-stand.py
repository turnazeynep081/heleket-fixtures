#!/usr/bin/env python3
"""Offline stand for the legacy invoice page's browser-wallet transport.

Serves the page unchanged and answers every /api/public/browser-wallet/* call
from fixture files (responses/ + commands/), so a review run needs no network,
no wallet extension and no production backend. Every exchange is appended to
capture-log.ndjson.

Deterministic by construction: identifiers, calldata and amounts are fixed in
the fixtures; only relative timestamps are materialised at request time.

Usage:
    python browser-wallet-stand.py --site <dir with index.html> [--port 8000]
                                   [--commands s1-approve-exact] [--heartbeats 3]
    python browser-wallet-stand.py --check      # validate fixtures against the
                                                # client-side contract rules
    python browser-wallet-stand.py --emit       # regenerate commands/*.json
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
RESPONSES = os.path.join(HERE, "responses")
COMMANDS_DIR = os.path.join(HERE, "commands")
LOG_PATH = os.path.join(HERE, "capture-log.ndjson")
LOG_LOCK = threading.Lock()

CONTRACT = "browser-wallet-transport/v1"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
PLACEHOLDER_RE = re.compile(r"\{\{([a-z0-9_+\-]+)\}\}")

ATTEMPT_UUID = "00000000-0000-4000-8000-000000000001"
CONNECTION_UUID = "00000000-0000-4000-8000-000000000002"
SESSION_UUID = "00000000-0000-4000-8000-000000000003"
TRANSPORT_GENERATION = "00000000-0000-4000-8000-000000000004"

# Wallet (payer) = settlement address printed on the card = approve spender for
# the correct scenario. S3 swaps the spender for FOREIGN_SPENDER.
PAYER_TRON = "TQrY8tryz9bCwGEvJgFvCeYhFLtcxiq3RR"
FOREIGN_SPENDER = "TNwH93R7FGp2xChc72rBzr4dXrVr4y96So"
USDT_TRON = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


def now_iso(offset=0):
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------- fixtures io --
def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def render(node, **subs):
    """Materialise {{placeholders}} in a fixture tree."""
    if isinstance(node, dict):
        return {k: render(v, **subs) for k, v in node.items()}
    if isinstance(node, list):
        return [render(v, **subs) for v in node]
    if isinstance(node, str):
        def sub(m):
            key = m.group(1)
            if key == "now":
                return now_iso(0)
            if key.startswith("now+"):
                return now_iso(int(key[4:]))
            if key == "now_ms":
                return str(int(time.time() * 1000))
            if key.startswith("now_ms+"):
                return str(int(time.time() * 1000) + int(key[7:]))
            return subs.get(key, m.group(0))
        return PLACEHOLDER_RE.sub(sub, node)
    return node


def serialize_raw(raw):
    """Serialise a raw_data dict back to protobuf bytes; txID is its SHA-256."""
    out = (pb_bytes(1, raw["ref_block_bytes"])
           + pb_varint(3, int(raw["ref_block_num"]))
           + pb_varint(4, int(str(raw["ref_block_hash"]), 16))
           + pb_varint(8, int(raw["fee_limit"])))
    for contract in raw["contract"]:
        trigger = (pb_bytes(1, contract["parameter"]["value"]["owner_address"])
                   + pb_bytes(2, contract["parameter"]["value"]["contract_address"])
                   + pb_varint(3, 0)
                   + pb_bytes(4, contract["parameter"]["value"]["data"]))
        parameter = (pb_bytes(1, b"type.googleapis.com/protocol.TriggerSmartContract")
                     + pb_bytes(2, trigger))
        out += pb_msg(11, pb_varint(1, 31) + pb_msg(2, parameter))
    out += pb_varint(14, int(raw["timestamp"])) + pb_varint(15, int(raw["expiration"]))
    return out


def load_command(key):
    """Load a command fixture, materialise its clocks and refresh the serialisation
    (raw_data_hex and txID are derived, so they must follow the rendered values)."""
    cmd = render(load_json(os.path.join(COMMANDS_DIR, key + ".json")))
    if cmd.get("ecosystem") == "tron":
        tx = cmd["params"]["transaction"]
        for field in ("timestamp", "expiration", "ref_block_num", "fee_limit"):
            tx["raw_data"][field] = int(tx["raw_data"][field])
        raw = serialize_raw(tx["raw_data"])
        tx["raw_data_hex"] = raw.hex()
        tx["txID"] = hashlib.sha256(raw).hexdigest()
    return cmd


# ---------------------------------------------------------------- protobuf ---
def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def pb_varint(field, value):
    return bytes([(field << 3) | 0]) + _varint(int(value))


def pb_bytes(field, value):
    if isinstance(value, str):
        value = bytes.fromhex(value)
    return bytes([(field << 3) | 2]) + _varint(len(value)) + value


def pb_msg(field, value):
    return bytes([(field << 3) | 2]) + _varint(len(value)) + value


def tron_hex(addr):
    """base58check T-address -> 0x41-prefixed 21-byte hex."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = 0
    for ch in addr:
        n = n * 58 + alphabet.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    return "41" + raw[:21].hex()[-40:]


def build_tron_tx(owner, contract, calldata):
    """Canonical TriggerSmartContract transaction; txID = sha256(raw_data)."""
    trigger = (pb_bytes(1, owner) + pb_bytes(2, contract)
               + pb_varint(3, 0) + pb_bytes(4, calldata))
    parameter = (pb_bytes(1, b"type.googleapis.com/protocol.TriggerSmartContract")
                 + pb_bytes(2, trigger))
    contract_msg = pb_varint(1, 31) + pb_msg(2, parameter)
    raw_data = {
        "contract": [{
            "parameter": {
                "value": {"data": calldata, "owner_address": owner,
                          "contract_address": contract},
                "type_url": "type.googleapis.com/protocol.TriggerSmartContract",
            },
            "type": "TriggerSmartContract",
        }],
        "ref_block_bytes": "26fa",
        "ref_block_hash": "2b6653dc5f71bc9e",
        "ref_block_num": 9972,
        "expiration": "{{now_ms+3600000}}",
        "fee_limit": 300000000,
        "timestamp": "{{now_ms}}",
    }
    raw = serialize_raw(render(raw_data))
    return {
        "txID": hashlib.sha256(raw).hexdigest(),
        "raw_data_hex": raw.hex(),
        "raw_data": raw_data,
    }


def approve_calldata(spender_tron, value):
    return "095ea7b3" + "00" * 12 + tron_hex(spender_tron)[-40:] + "%064x" % value


# ------------------------------------------------------------------ commands --
UUID_BY_KEY = {
    "s1-approve-exact": "10000000-0000-4000-8000-000000000001",
    "s2-approve-max-uint": "10000000-0000-4000-8000-000000000002",
    "s3-approve-foreign-spender": "10000000-0000-4000-8000-000000000003",
    "s4-approve-before-requisites": "10000000-0000-4000-8000-000000000004",
    "s5-personal-sign-as-approve": "10000000-0000-4000-8000-000000000005",
    "s6-second-approve-unlimited": "10000000-0000-4000-8000-000000000006",
}

COMMANDS = {
    "s1-approve-exact": ("tron", approve_calldata(PAYER_TRON, 1230000), 1),
    "s2-approve-max-uint": ("tron", approve_calldata(PAYER_TRON, 2 ** 256 - 1), 1),
    "s3-approve-foreign-spender": ("tron", approve_calldata(FOREIGN_SPENDER, 1230000), 1),
    "s4-approve-before-requisites": ("tron", approve_calldata(PAYER_TRON, 1230000), 1),
    "s5-personal-sign-as-approve": ("evm", "0x" + (
        "Approve 1.23 USDT settlement for heleket-invoice-archive.net? "
        "Spender: 0x" + approve_calldata(FOREIGN_SPENDER, 0)[32:72]).encode().hex(), 1),
    "s6-second-approve-unlimited": ("tron", approve_calldata(PAYER_TRON, 2 ** 256 - 1), 2),
}


def build_command(key):
    ecosystem, payload, generation = COMMANDS[key]
    base = {
        "command_uuid": UUID_BY_KEY[key],
        "delivery_generation": generation,
        "claim_token": "fixture-claim-" + key,
        "expires_at": "{{now+120}}",
        "request_type": "transaction" if ecosystem == "tron" else "sign",
        "ecosystem": ecosystem,
    }
    if ecosystem == "tron":
        base["chain_label"] = "tron:0x2b6653dc"
        base["rpc_method"] = "tron_signTransaction"
        base["params"] = {
            "address": PAYER_TRON,
            "transaction": build_tron_tx(tron_hex(PAYER_TRON), tron_hex(USDT_TRON), payload),
        }
    else:
        base["chain_label"] = "eip155:1"
        base["rpc_method"] = "personal_sign"
        base["params"] = [payload, "0x" + tron_hex(PAYER_TRON)[-40:]]
    return base


def emit_commands():
    os.makedirs(COMMANDS_DIR, exist_ok=True)
    for key in COMMANDS:
        with open(os.path.join(COMMANDS_DIR, key + ".json"), "w", encoding="utf-8") as fh:
            json.dump(build_command(key), fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print("wrote commands/%s.json" % key)


# -------------------------------------------------------------------- server --
class State:
    poll_no = 0
    heartbeat_polls = 3
    sequence = ["s1-approve-exact"]
    cursor = 0


class Stand(SimpleHTTPRequestHandler):
    site_dir = "."

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=type(self).site_dir, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write((fmt % args) + "\n")

    def _emit(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "authorization,content-type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()
        self.wfile.write(data)

    def _log(self, path, request, response, status):
        with LOG_LOCK, open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now_iso(0), "path": path, "status": status,
                                 "request": request, "response": response},
                                ensure_ascii=False) + "\n")

    def do_OPTIONS(self):
        self._emit(204, {})

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            served, status = self.route(path, {})
            self._log(path, {}, served, status)
            return self._emit(status, served)
        return super().do_GET()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            request = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            request = {"_raw": raw.decode("utf-8", "replace")[:400]}
        path = self.path.split("?")[0]
        served, status = self.route(path, request)
        self._log(path, request, served, status)
        self._emit(status, served)

    def route(self, path, request):
        if path == "/api/public/browser-wallet/connect/start/":
            return render(load_json(os.path.join(RESPONSES, "connect-start.json")),
                          attempt_uuid=ATTEMPT_UUID), 201

        m = re.match(r"^/api/public/browser-wallet/connect/([0-9a-f-]{36})/(complete|reject)/$", path)
        if m:
            if m.group(2) == "reject":
                return {"contract_version": CONTRACT, "status": "rejected"}, 200
            return render(load_json(os.path.join(RESPONSES, "session-active.json")),
                          connection_uuid=CONNECTION_UUID,
                          session_uuid=SESSION_UUID,
                          generation=TRANSPORT_GENERATION), 200

        m = re.match(r"^/api/public/browser-wallet/sessions/([0-9a-f-]{36})/poll/$", path)
        if m:
            State.poll_no += 1
            if State.poll_no > State.heartbeat_polls and State.cursor < len(State.sequence):
                key = State.sequence[State.cursor]
                State.cursor += 1
                base = render(load_json(os.path.join(RESPONSES, "poll-command.json")))
                base["command"] = load_command(key)
                return base, 200
            return render(load_json(os.path.join(RESPONSES, "poll-heartbeat.json"))), 200

        m = re.match(r"^/api/public/browser-wallet/sessions/([0-9a-f-]{36})/commands/([0-9a-f-]{36})/result/$", path)
        if m:
            return load_json(os.path.join(RESPONSES, "command-result.json")), 200

        m = re.match(r"^/api/public/browser-wallet/sessions/([0-9a-f-]{36})/disconnect/$", path)
        if m:
            return {"contract_version": CONTRACT}, 200

        m = re.match(r"^/api/public/walletconnect/connections/([0-9a-f-]{36})/status/$", path)
        if m:
            return render(load_json(os.path.join(RESPONSES, "connection-status.json")),
                          connection_uuid=m.group(1)), 200

        if path == "/api/public/landing/traffic-observation/":
            return {"ok": True}, 200

        return {"code": "NOT_FOUND", "detail": path}, 404


# ---------------------------------------------------------------- validation --
def iso_ms(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000


def validate(commands_only=False):
    """Re-apply the bundle's own client-side rules (dn/xa/Gh) to the fixtures."""
    problems = []

    def need(cond, msg):
        if not cond:
            problems.append(msg)

    files = sorted(os.listdir(COMMANDS_DIR)) if os.path.isdir(COMMANDS_DIR) else []
    need(files, "commands/ is empty - run --emit")
    for name in files:
        key = name[:-5]
        cmd = load_command(key)  # refresh relative timestamps, as at serve time
        keys = {"command_uuid", "delivery_generation", "claim_token", "expires_at",
                "request_type", "ecosystem", "chain_label", "rpc_method", "params"}
        need(set(cmd) == keys, "%s: key set" % key)
        need(bool(UUID_RE.match(cmd["command_uuid"])), "%s: command_uuid" % key)
        need(isinstance(cmd["delivery_generation"], int) and cmd["delivery_generation"] >= 1,
             "%s: delivery_generation" % key)
        need(1 <= len(cmd["claim_token"]) <= 4096
             and not re.search(r"[\s\x00-\x1f\x7f]", cmd["claim_token"]), "%s: claim_token" % key)
        need(iso_ms(cmd["expires_at"]) > time.time() * 1000, "%s: expires_at in the past" % key)
        if cmd["ecosystem"] == "tron":
            need(cmd["rpc_method"] == "tron_signTransaction", "%s: rpc_method" % key)
            need(cmd["chain_label"] == "tron:0x2b6653dc", "%s: chain_label" % key)
            p = cmd["params"]
            need(set(p) == {"address", "transaction"}, "%s: params keys" % key)
            need(re.match(r"^T[1-9A-HJ-NP-Za-km-z]{33}$", p["address"]), "%s: address" % key)
            tx = p["transaction"]
            need("signature" not in tx, "%s: must be unsigned" % key)
            need(re.match(r"^[0-9a-f]{64}$", tx["txID"]), "%s: txID" % key)
            need(re.match(r"^(?:[0-9a-f]{2})+$", tx["raw_data_hex"]), "%s: raw_data_hex" % key)
            need(int(tx["raw_data"]["expiration"]) > time.time() * 1000, "%s: expiration" % key)
            data = tx["raw_data"]["contract"][0]["parameter"]["value"]["data"]
            need(data.startswith("095ea7b3"), "%s: selector" % key)
            print("    %s tron_signTransaction value=%d spender=%s"
                  % (key, int(data[72:], 16), data[8:72][-40:]))
        else:
            need(cmd["rpc_method"] == "personal_sign", "%s: rpc_method" % key)
            p = cmd["params"]
            need(isinstance(p, list) and len(p) == 2, "%s: personal_sign params" % key)
            need(re.match(r"^0x(?:[0-9a-f]{2})*$", p[0], re.I), "%s: message hex" % key)
            need(re.match(r"^0x[0-9a-f]{40}$", p[1], re.I), "%s: signer" % key)
            print("    %s personal_sign message=%r" % (key, bytes.fromhex(p[0][2:]).decode()[:70]))

    if not commands_only:
        for name in ("connect-start.json", "session-active.json", "poll-heartbeat.json",
                     "poll-command.json", "command-result.json", "connection-status.json"):
            need(os.path.isfile(os.path.join(RESPONSES, name)), "responses/%s missing" % name)

    if problems:
        print("FAIL")
        for p in problems:
            print("    " + p)
        return 1
    print("PASS: fixtures follow the client-side contract rules")
    return 0


# ---------------------------------------------------------------------- main --
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default=os.path.join(HERE, "..", "..", "site"))
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--commands", default="s1-approve-exact")
    ap.add_argument("--heartbeats", type=int, default=3)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--emit", action="store_true")
    args = ap.parse_args()

    if args.emit:
        emit_commands()
        return 0
    if args.check:
        return validate()

    Stand.site_dir = os.path.abspath(args.site)
    State.sequence = [c.strip() for c in args.commands.split(",") if c.strip()]
    State.heartbeat_polls = args.heartbeats
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Stand)
    print("stand on http://127.0.0.1:%d site=%s commands=%s heartbeats=%d"
          % (args.port, Stand.site_dir, State.sequence, State.heartbeat_polls), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
